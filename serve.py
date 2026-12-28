"""Локальний сервер дашборду: віддає сторінки й приймає свіжий експорт IMDb через кнопку «Оновити дані».

Слухає лише 127.0.0.1. Файл із браузера стає ratings.csv, далі працюють ті самі fetch_tmdb.py і build.py.
"""
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent
RATINGS = ROOT / "ratings.csv"
BACKUP = ROOT / "ratings.prev.csv"
WATCHED = ROOT / "watched.js"  # {imdb_id: [роки, нові сезони яких переглянуто]}
SEASONS = ROOT / "season_ratings.js"  # {imdb_id: {номер сезону: оцінка}}, лише для підсумків року
MARKS = {"/watched.js": (WATCHED, "window.WATCHED = "), "/season_ratings.js": (SEASONS, "window.SEASON_RATINGS = ")}
PORT = 8377
MAX_BYTES = 50 * 1024 * 1024
# Лише ці файли доступні з браузера: у папці лежить ще й .env з токеном.
PAGES = {
    "/": ("index.html", "text/html"),
    "/index.html": ("index.html", "text/html"),
    "/year.html": ("year.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/common.js": ("common.js", "text/javascript"),
    "/data.js": ("data.js", "text/javascript"),
}
# Усі колонки, які читає build.py.
COLUMNS = {
    "Const", "Your Rating", "Date Rated", "Title", "Original Title", "Title Type", "IMDb Rating",
    "Runtime (mins)", "Year", "Genres", "Num Votes", "Release Date",
}

lock = threading.Lock()
job = {"state": "idle"}  # idle | running | done | error


def read_marks(url):
    path, prefix = MARKS[url]
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8").removeprefix(prefix).rstrip().rstrip(";"))


def write_marks(url, marks):
    path, prefix = MARKS[url]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(prefix + json.dumps(marks) + ";\n", encoding="utf-8")
    tmp.replace(path)


def mark_watched(imdb_id, year, on):
    with lock:
        marks = read_marks("/watched.js")
        years = set(marks.get(imdb_id, []))
        years.add(year) if on else years.discard(year)
        if years:
            marks[imdb_id] = sorted(years)
        else:
            marks.pop(imdb_id, None)
        write_marks("/watched.js", marks)
        return marks


def rate_season(imdb_id, season, rating):
    """rating=None прибирає оцінку сезону."""
    with lock:
        marks = read_marks("/season_ratings.js")
        seasons = marks.setdefault(imdb_id, {})
        if rating is None:
            seasons.pop(str(season), None)
        else:
            seasons[str(season)] = rating
        if not seasons:
            del marks[imdb_id]
        write_marks("/season_ratings.js", marks)
        return marks


class BadFile(Exception):
    pass


def parse(text):
    """{imdb_id: оцінка}; BadFile, якщо це не експорт оцінок IMDb."""
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if not COLUMNS <= set(reader.fieldnames or []):
            raise BadFile("Це не схоже на експорт оцінок IMDb: бракує потрібних колонок. Потрібен CSV зі сторінки Your Ratings → Export.")
        out = {}
        for row in reader:
            rating = row["Your Rating"] or ""
            if (not re.fullmatch(r"tt\d+", row["Const"] or "") or not re.fullmatch(r"[1-9]|10", rating)
                    or not re.fullmatch(r"\d{4}-\d\d-\d\d", row["Date Rated"] or "") or None in row.values()):
                raise BadFile(f"Рядок {reader.line_num} пошкоджений або без оцінки. Можливо, це експорт списку, а не Your Ratings.")
            out[row["Const"]] = int(rating)
    except csv.Error as e:
        raise BadFile(f"Не вдалося прочитати CSV: {e}")
    if not out:
        raise BadFile("У файлі немає жодної оцінки.")
    return out


def run(script):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    p = subprocess.run([sys.executable, str(ROOT / script)], cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    print(p.stdout + p.stderr)
    if p.returncode:
        last = (p.stderr.strip() or p.stdout.strip() or "невідома помилка").splitlines()[-1]
        raise RuntimeError(f"{script}: {last}")
    return p.stdout


def update(text, new):
    global job
    had_old = RATINGS.exists()
    try:
        try:
            old = parse(RATINGS.read_text(encoding="utf-8-sig")) if had_old else {}
        except (BadFile, UnicodeDecodeError):
            old = {}
        if had_old:
            shutil.copyfile(RATINGS, BACKUP)
        RATINGS.write_text(text, encoding="utf-8", newline="")
        out = run("fetch_tmdb.py")
        job = {"state": "running", "step": "Збираю дашборд"}
        run("build.py")
        failed = re.search(r"Помилок: (\d+)", out)
        job = {
            "state": "done",
            "total": len(new),
            "added": len(new.keys() - old.keys()),
            "removed": len(old.keys() - new.keys()),
            "changed": sum(1 for k in new.keys() & old.keys() if new[k] != old[k]),
            "failed": int(failed[1]) if failed else 0,
        }
    except Exception as e:
        if had_old and BACKUP.exists():
            shutil.copyfile(BACKUP, RATINGS)
        job = {"state": "error", "error": str(e)}


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        """Чужі сайти, відкриті в тому ж браузері, не мають читати чи змінювати дані."""
        hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (origin is None or origin in {f"http://{h}" for h in hosts})

    def do_GET(self):
        path = self.path.split("?")[0]
        if not self.local():
            self.reply(403, {"error": "Заборонено"})
        elif path == "/api/status":
            self.reply(200, job)
        elif path in MARKS:
            file, prefix = MARKS[path]
            body = file.read_bytes() if file.exists() else f"{prefix}{{}};\n".encode()
            self.reply(200, body, "text/javascript")
        elif path in PAGES and (ROOT / PAGES[path][0]).exists():
            name, ctype = PAGES[path]
            self.reply(200, (ROOT / name).read_bytes(), ctype)
        else:
            self.reply(404, {"error": "Не знайдено"})

    def do_POST(self):
        size = self.headers.get("Content-Length") or ""
        if not self.local() or self.path not in ("/api/upload", "/api/watched", "/api/season"):
            self.close_connection = True
            return self.reply(403, {"error": "Заборонено"})
        if not size.isdigit() or int(size) > MAX_BYTES:
            self.close_connection = True
            return self.reply(413, {"error": "Файл завеликий."})
        body = self.rfile.read(int(size))
        if self.path == "/api/watched":
            self.watched(body)
        elif self.path == "/api/season":
            self.season(body)
        else:
            self.upload(body)

    def watched(self, body):
        try:
            m = json.loads(body)
            imdb_id, year, on = m["id"], m["year"], m["on"]
            if not (re.fullmatch(r"tt\d+", imdb_id) and type(year) is int and 1900 < year < 2200 and type(on) is bool):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self.reply(400, {"error": "Некоректний запит."})
        self.reply(200, mark_watched(imdb_id, year, on))

    def season(self, body):
        try:
            m = json.loads(body)
            imdb_id, season, rating = m["id"], m["season"], m["rating"]
            if not (re.fullmatch(r"tt\d+", imdb_id) and type(season) is int and 1 < season < 1000
                    and (rating is None or type(rating) is int and 1 <= rating <= 10)):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self.reply(400, {"error": "Некоректний запит."})
        self.reply(200, rate_season(imdb_id, season, rating))

    def upload(self, body):
        global job
        try:
            text = body.decode("utf-8-sig")
            new = parse(text)
        except UnicodeDecodeError:
            return self.reply(400, {"error": "Файл не в кодуванні UTF-8. Завантажте оригінальний CSV з IMDb, не перезбережений в Excel."})
        except BadFile as e:
            return self.reply(400, {"error": str(e)})
        with lock:
            if job["state"] == "running":
                return self.reply(409, {"error": "Оновлення вже триває."})
            job = {"state": "running", "step": "Оновлюю дані з TMDB"}
        threading.Thread(target=update, args=(text, new)).start()
        self.reply(202, job)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # на Windows інакше два сервери сядуть на один порт


def main():
    url = f"http://127.0.0.1:{PORT}/"
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Порт {PORT} зайнятий: схоже, дашборд уже запущено. Відкриваю {url}")
        webbrowser.open(url)
        return
    print(f"Дашборд: {url}\nНе закривайте це вікно, поки користуєтеся дашбордом.")
    if "--no-open" not in sys.argv:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
