"""Cliente HTTP ligero para Turso (libSQL) compatible con la API básica de sqlite3.

Se activa automáticamente cuando están definidas TURSO_DATABASE_URL y TURSO_AUTH_TOKEN.
No requiere librerías nativas (usa stdlib urllib.request sobre /v2/pipeline).
"""
import base64
import json
import urllib.request
import urllib.error


def _normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://"):]
    return url


def _encode_arg(val):
    if val is None:
        return {"type": "null"}
    if isinstance(val, bool):
        return {"type": "integer", "value": "1" if val else "0"}
    if isinstance(val, int):
        return {"type": "integer", "value": str(val)}
    if isinstance(val, float):
        return {"type": "float", "value": val}
    if isinstance(val, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(val)).decode("ascii")}
    return {"type": "text", "value": str(val)}


def _decode_cell(cell):
    t = cell.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(cell["value"])
    if t == "float":
        return float(cell["value"])
    if t == "blob":
        return base64.b64decode(cell["base64"])
    return cell.get("value")


class TursoRow:
    """Fila compatible con dict(row), row['col'] y row[idx]."""

    def __init__(self, cols, values):
        self._cols = list(cols)
        self._values = list(values)
        self._map = dict(zip(self._cols, self._values))

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def get(self, key, default=None):
        return self._map.get(key, default)

    def keys(self):
        return self._cols

    def values(self):
        return self._values

    def items(self):
        return self._map.items()

    def __iter__(self):
        return iter(self._map.items())

    def __contains__(self, key):
        return key in self._map

    def __repr__(self):
        return f"TursoRow({self._map!r})"


class TursoCursor:
    def __init__(self, rows, lastrowid=None, rowcount=0):
        self._rows = rows
        self._pos = 0
        self.lastrowid = lastrowid
        self.rowcount = rowcount

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self):
        rows = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rows

    def __iter__(self):
        return iter(self.fetchall())


class TursoConnection:
    def __init__(self, url: str, token: str, timeout: int = 30):
        self.base_url = _normalize_url(url)
        self.token = token.strip()
        self.timeout = timeout

    def _pipeline(self, stmts):
        requests = []
        for sql, params in stmts:
            req = {"sql": sql}
            if params:
                req["args"] = [_encode_arg(p) for p in params]
            requests.append({"type": "execute", "stmt": req})
        requests.append({"type": "close"})

        payload = json.dumps({"requests": requests}).encode("utf-8")
        http_req = urllib.request.Request(
            f"{self.base_url}/v2/pipeline",
            data=payload,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(http_req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"Turso HTTP {e.code}: {detail}") from e

        results = data.get("results", [])
        out = []
        for item in results:
            if item.get("type") == "error":
                err = item.get("error", {})
                raise RuntimeError(f"Turso SQL error: {err.get('message', err)}")
            res = item.get("response", {})
            if res.get("type") != "execute":
                continue
            exec_res = res.get("result", {})
            cols = [c["name"] for c in exec_res.get("cols", [])]
            rows = [
                TursoRow(cols, [_decode_cell(cell) for cell in r])
                for r in exec_res.get("rows", [])
            ]
            raw_id = exec_res.get("last_insert_rowid")
            last_id = int(raw_id) if raw_id is not None else None
            affected = int(exec_res.get("affected_row_count") or 0)
            out.append(TursoCursor(rows, lastrowid=last_id, rowcount=affected))
        return out

    def execute(self, sql: str, params=()):
        return self._pipeline([(sql, tuple(params))])[0]

    def executescript(self, script: str):
        stmts = []
        buf = []
        in_str = False
        i = 0
        while i < len(script):
            ch = script[i]
            if ch == "'":
                in_str = not in_str
                buf.append(ch)
            elif ch == ";" and not in_str:
                stmt = "".join(buf).strip()
                if stmt:
                    stmts.append((stmt, ()))
                buf = []
            else:
                buf.append(ch)
            i += 1
        tail = "".join(buf).strip()
        if tail:
            stmts.append((tail, ()))
        if stmts:
            self._pipeline(stmts)

    def commit(self):
        # Cada llamada a /v2/pipeline es auto-commit en Turso.
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False
