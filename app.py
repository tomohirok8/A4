"""株ポートフォリオ管理アプリ (Flask)."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from flask import Flask, abort, jsonify, render_template, request

from db import connect, get_settings, init_db, now_jst, set_setting
from fundamentals import fetch_fundamentals
from prices import default_currency, fetch_fiscal_end_month, fetch_fx_rate, fetch_name, fetch_quote

FUNDAMENTALS_TTL = timedelta(hours=24)
FISCAL_TTL = timedelta(days=30)

app = Flask(__name__)
app.json.ensure_ascii = False

EDITABLE = {
    "symbol": str,
    "name": str,
    "currency": str,
    "avg_cost": float,
    "cost_fx_rate": float,
    "shares": float,
    "current_price": float,
    "dividend_per_share": float,
}
NULLABLE = {"current_price", "cost_fx_rate"}


def stamp() -> str:
    return now_jst().strftime("%Y-%m-%d %H:%M:%S")


def load_rates(conn) -> dict:
    """{通貨: {rate, updated_at}}。JPY は常に 1."""
    rates = {r["currency"]: {"rate": r["rate"], "updated_at": r["updated_at"]}
             for r in conn.execute("SELECT * FROM fx_rates")}
    rates["JPY"] = {"rate": 1.0, "updated_at": None}
    return rates


def enrich(row, rates: dict) -> dict:
    """DB の行に円換算の評価額・取得額・損得・配当額を付与する.

    株価・取得単価・1株配当はその銘柄の通貨のまま、計算結果は円。
    取得額は取得時レート（未入力なら現在レート）で円換算するので、
    損得額には為替差損益も含まれる。
    """
    h = dict(row)
    fx = (rates.get(h["currency"]) or {}).get("rate")
    cost_fx = h["cost_fx_rate"] or fx
    price = h["current_price"]
    h["fx_rate"] = fx
    h["cost"] = h["avg_cost"] * h["shares"] * cost_fx if cost_fx else None
    h["value"] = price * h["shares"] * fx if price is not None and fx else None
    ok = h["value"] is not None and h["cost"] is not None
    h["pl"] = h["value"] - h["cost"] if ok else None
    h["pl_rate"] = h["pl"] / h["cost"] * 100 if ok and h["cost"] else None
    h["dividend_total"] = h["dividend_per_share"] * h["shares"] * fx if fx else None
    # 税引後の配当額。税率は配当実績と同じ標準税率（日本株 20.315%、外国株 28.283%）
    h["dividend_net"] = (h["dividend_total"] * (1 - default_tax(h["currency"]) / 100)
                         if h["dividend_total"] is not None else None)
    # 配当利回り（銘柄の通貨どうしで計算するので為替は関係しない）
    dps = h["dividend_per_share"]
    h["yield_cost"] = dps / h["avg_cost"] * 100 if h["avg_cost"] else None
    h["yield_value"] = dps / price * 100 if price else None
    # 外貨建て銘柄は、その通貨での損得も出す（為替の影響を含まない）。合計には使わない
    h["pl_native"] = h["pl_native_rate"] = None
    if h["currency"] != "JPY" and price is not None:
        cost_native = h["avg_cost"] * h["shares"]
        h["pl_native"] = (price - h["avg_cost"]) * h["shares"]
        h["pl_native_rate"] = h["pl_native"] / cost_native * 100 if cost_native else None
    return h


def _parse(data: dict) -> dict:
    out = {}
    for key, cast in EDITABLE.items():
        if key not in data:
            continue
        val = data[key]
        if cast is float:
            if val in (None, ""):
                if key in NULLABLE:
                    out[key] = None
                    continue
                val = 0
            try:
                val = float(val)
            except (TypeError, ValueError):
                abort(400, f"{key} は数値で入力してください")
        else:
            val = str(val).strip()
            if key == "currency":
                val = val.upper()
                if not (len(val) == 3 and val.isalpha()):
                    abort(400, "通貨は JPY / USD のような3文字で入力してください")
        out[key] = val
    return out


def get_cash(conn) -> float:
    """買付余力（円）。settings に保存する。"""
    row = conn.execute("SELECT value FROM settings WHERE key = 'buying_power'").fetchone()
    return float(row["value"]) if row else 0.0


def get_principal(conn):
    """元金（円）。未入力なら None."""
    row = conn.execute("SELECT value FROM settings WHERE key = 'principal'").fetchone()
    return float(row["value"]) if row else None


def _holdings_payload(conn) -> dict:
    rates = load_rates(conn)
    rows = conn.execute("SELECT * FROM holdings ORDER BY id").fetchall()
    return {"holdings": [enrich(r, rates) for r in rows], "rates": rates, "cash": get_cash(conn),
            "principal": get_principal(conn)}


def _fill_name(data: dict) -> None:
    """銘柄コードがあって銘柄名が指定されていなければ、銘柄名を自動取得して入れる."""
    if data.get("symbol") and not data.get("name"):
        name = fetch_name(data["symbol"])
        if name:
            data["name"] = name


@app.get("/")
def index():
    return render_template("index.html")


# ---- 銘柄 (holdings) ----

@app.get("/api/holdings")
def list_holdings():
    with connect() as conn:
        return jsonify(_holdings_payload(conn))


@app.post("/api/holdings")
def add_holding():
    data = _parse(request.get_json(force=True) or {})
    data.setdefault("symbol", "")
    data.setdefault("currency", default_currency(data["symbol"]))
    _fill_name(data)
    cols = ", ".join(data)
    marks = ", ".join("?" for _ in data)
    with connect() as conn:
        conn.execute(f"INSERT INTO holdings ({cols}) VALUES ({marks})", list(data.values()))
        return jsonify(_holdings_payload(conn)), 201


@app.put("/api/holdings/<int:hid>")
def update_holding(hid: int):
    data = _parse(request.get_json(force=True) or {})
    if not data:
        abort(400, "更新項目がありません")
    # 銘柄コードを変えたら通貨も推定し直す（次の株価取得で正しい通貨に更新される）
    if "symbol" in data and "currency" not in data:
        data["currency"] = default_currency(data["symbol"])
    # 銘柄コードを変えたら銘柄名も取り直す
    if "symbol" in data:
        _fill_name(data)
    sets = ", ".join(f"{k} = ?" for k in data)
    with connect() as conn:
        cur = conn.execute(f"UPDATE holdings SET {sets} WHERE id = ?", [*data.values(), hid])
        if cur.rowcount == 0:
            abort(404)
        return jsonify(_holdings_payload(conn))


@app.delete("/api/holdings/<int:hid>")
def delete_holding(hid: int):
    with connect() as conn:
        conn.execute("DELETE FROM holdings WHERE id = ?", (hid,))
    return "", 204


@app.post("/api/holdings/fill-names")
def fill_names():
    """銘柄名が空の行（保有銘柄・配当実績）の銘柄名をまとめて自動取得する."""
    with connect() as conn:
        targets = {r["symbol"].strip().upper() for table in ("holdings", "dividend_records")
                   for r in conn.execute(f"SELECT symbol FROM {table} WHERE symbol != '' AND TRIM(name) = ''")}
    names = {}
    if targets:
        with ThreadPoolExecutor(max_workers=8) as pool:
            names = dict(zip(targets, pool.map(fetch_name, targets)))
    filled = 0
    with connect() as conn:
        for sym, name in names.items():
            if not name:
                continue
            for table in ("holdings", "dividend_records"):
                cur = conn.execute(f"UPDATE {table} SET name = ? WHERE UPPER(TRIM(symbol)) = ? AND TRIM(name) = ''",
                                   (name, sym))
                filled += cur.rowcount
        payload = _holdings_payload(conn)
    payload["filled"] = filled
    payload["not_found"] = sorted(s for s, n in names.items() if not n)
    return jsonify(payload)


# ---- 為替レート ----

@app.put("/api/fx/<currency>")
def set_fx_rate(currency: str):
    currency = currency.upper()
    if currency == "JPY":
        abort(400, "JPY のレートは変更できません")
    try:
        rate = float((request.get_json(force=True) or {}).get("rate"))
    except (TypeError, ValueError):
        abort(400, "レートは数値で入力してください")
    if rate <= 0:
        abort(400, "レートは正の数で入力してください")
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO fx_rates (currency, rate, updated_at) VALUES (?, ?, ?)",
                     (currency, rate, stamp()))
        return jsonify(_holdings_payload(conn))


# ---- 買付余力 ----

@app.put("/api/cash")
def set_cash():
    try:
        cash = float((request.get_json(force=True) or {}).get("cash") or 0)
    except (TypeError, ValueError):
        abort(400, "買付余力は数値で入力してください")
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('buying_power', ?)", (str(cash),))
        return jsonify(_holdings_payload(conn))


@app.put("/api/principal")
def set_principal():
    """元金。空欄なら未入力に戻す."""
    val = (request.get_json(force=True) or {}).get("principal")
    with connect() as conn:
        if val in (None, ""):
            conn.execute("DELETE FROM settings WHERE key = 'principal'")
        else:
            try:
                val = float(val)
            except (TypeError, ValueError):
                abort(400, "元金は数値で入力してください")
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('principal', ?)", (str(val),))
        return jsonify(_holdings_payload(conn))


# ---- 現在値・為替レート取得 ----

@app.post("/api/prices/refresh")
def refresh_prices():
    errors = []
    ts = stamp()
    with connect() as conn:
        rows = conn.execute("SELECT id, symbol, name, currency FROM holdings WHERE symbol != ''").fetchall()
        currencies = set()
        for r in rows:
            try:
                price, currency = fetch_quote(r["symbol"])
            except Exception as e:  # noqa: BLE001
                errors.append(str(e) if isinstance(e, ValueError) else f"{r['symbol']}: {e}")
                currencies.add(r["currency"])
                continue
            currencies.add(currency)
            if not r["name"].strip():  # 銘柄名が空なら自動で入れる
                name = fetch_name(r["symbol"])
                if name:
                    conn.execute("UPDATE holdings SET name = ? WHERE id = ?", (name, r["id"]))
            conn.execute(
                "UPDATE holdings SET current_price = ?, currency = ?, price_updated_at = ? WHERE id = ?",
                (price, currency, ts, r["id"]),
            )
        for currency in sorted(currencies - {"JPY"}):
            try:
                rate = fetch_fx_rate(currency)
            except Exception as e:  # noqa: BLE001
                errors.append(str(e))
                continue
            conn.execute("INSERT OR REPLACE INTO fx_rates (currency, rate, updated_at) VALUES (?, ?, ?)",
                         (currency, rate, ts))
        payload = _holdings_payload(conn)
    payload["errors"] = errors
    return jsonify(payload)


# ---- 設定 ----

def _mask(key: str) -> str:
    return ("•" * 8 + key[-4:]) if key else ""


@app.get("/api/settings")
def read_settings():
    s = get_settings()
    return jsonify({"sec_contact": s.get("sec_contact", ""),
                    "edinet_api_key_set": bool(s.get("edinet_api_key")),
                    "edinet_api_key_masked": _mask(s.get("edinet_api_key", ""))})


@app.put("/api/settings")
def write_settings():
    data = request.get_json(force=True) or {}
    if "sec_contact" in data:
        contact = str(data["sec_contact"] or "").strip()
        if contact and "@" not in contact:
            abort(400, "SEC の連絡先には名前とメールアドレスを入力してください（例: Taro Yamada taro@example.com）")
        set_setting("sec_contact", contact)
    if "edinet_api_key" in data:  # 空文字で削除、キーが無い場合は変更しない
        set_setting("edinet_api_key", str(data["edinet_api_key"] or "").strip())
    # 設定が変わったら財務情報のキャッシュを捨てて、次回から新しい設定で取得する
    with connect() as conn:
        conn.execute("DELETE FROM fundamentals WHERE symbol NOT LIKE '\\_\\_%' ESCAPE '\\'")
    return read_settings()


# ---- 財務情報 ----

@app.get("/api/fundamentals/<symbol>")
def get_fundamentals(symbol: str):
    """財務情報を返す。24時間以内に取得済みならキャッシュを使う（?refresh=1 で再取得）."""
    symbol = symbol.strip().upper()
    if not symbol:
        abort(400, "銘柄コードがありません")
    refresh = request.args.get("refresh") == "1"
    with connect() as conn:
        cached = conn.execute("SELECT * FROM fundamentals WHERE symbol = ?", (symbol,)).fetchone()
    if cached and not refresh:
        fetched = datetime.fromisoformat(cached["fetched_at"])
        if now_jst() - fetched < FUNDAMENTALS_TTL:
            return jsonify({**json.loads(cached["data"]), "fetched_at": fetched.strftime("%Y-%m-%d %H:%M"),
                            "cached": True})
    try:
        data = fetch_fundamentals(symbol, get_settings())
    except ValueError as e:
        if cached:  # 取得に失敗したら古いキャッシュでも返す
            fetched = datetime.fromisoformat(cached["fetched_at"])
            return jsonify({**json.loads(cached["data"]), "fetched_at": fetched.strftime("%Y-%m-%d %H:%M"),
                            "cached": True, "warning": f"最新の取得に失敗したため前回のデータです（{e}）"})
        abort(400, str(e))
    now = now_jst()
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO fundamentals (symbol, data, fetched_at) VALUES (?, ?, ?)",
                     (symbol, json.dumps(data, ensure_ascii=False), now.isoformat()))
    return jsonify({**data, "fetched_at": now.strftime("%Y-%m-%d %H:%M"), "cached": False})


# ---- 日次スナップショット ----

@app.post("/api/snapshots")
def save_snapshot():
    now = now_jst()
    date = now.strftime("%Y-%m-%d")
    with connect() as conn:
        rates = load_rates(conn)
        rows = [enrich(r, rates) for r in conn.execute(
            "SELECT * FROM holdings WHERE symbol != '' ORDER BY id").fetchall()]
        if not rows:
            abort(400, "保存する銘柄がありません")
        no_fx = sorted({h["currency"] for h in rows if h["fx_rate"] is None})
        if no_fx:
            abort(400, "為替レートが未設定です: " + ", ".join(no_fx) + "（現在値を取得するか、レートを入力してください）")
        missing = [h["symbol"] for h in rows if h["current_price"] is None]
        if missing:
            abort(400, "現在株価が未設定の銘柄があります: " + ", ".join(missing))

        total_value = sum(h["value"] for h in rows)
        total_cost = sum(h["cost"] for h in rows)
        total_pl = total_value - total_cost
        cash = get_cash(conn)
        principal = get_principal(conn)
        used = {h["currency"]: rates[h["currency"]]["rate"] for h in rows if h["currency"] != "JPY"}

        # 同日のデータは上書き
        conn.execute("DELETE FROM snapshots WHERE date = ?", (date,))
        conn.execute(
            "INSERT INTO snapshots (date, total_value, total_cost, total_pl, saved_at, fx_rates, cash, principal)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (date, total_value, total_cost, total_pl, now.strftime("%Y-%m-%d %H:%M:%S"),
             json.dumps(used) if used else None, cash, principal),
        )
        # 同じ銘柄コードが複数行ある場合は合算して保存
        # price / avg_cost は銘柄の通貨、value / cost / pl は円
        merged: dict = {}
        for h in rows:
            key = h["symbol"].upper()
            m = merged.setdefault(key, {"name": h["name"], "price": h["current_price"],
                                        "currency": h["currency"], "fx_rate": h["fx_rate"],
                                        "shares": 0.0, "value": 0.0, "cost": 0.0, "cost_native": 0.0})
            m["shares"] += h["shares"]
            m["value"] += h["value"]
            m["cost"] += h["cost"]
            m["cost_native"] += h["avg_cost"] * h["shares"]
        for sym, m in merged.items():
            avg_cost = m["cost_native"] / m["shares"] if m["shares"] else 0
            conn.execute(
                "INSERT INTO snapshot_items (date, symbol, name, price, shares, value, avg_cost, cost, pl,"
                " currency, fx_rate) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (date, sym, m["name"], m["price"], m["shares"], m["value"], avg_cost, m["cost"],
                 m["value"] - m["cost"], m["currency"], m["fx_rate"]),
            )
    return jsonify({"date": date, "total_value": total_value, "total_cost": total_cost, "total_pl": total_pl,
                    "cash": cash, "principal": principal})


@app.get("/api/snapshots")
def list_snapshots():
    with connect() as conn:
        snaps = [dict(r) for r in conn.execute("SELECT * FROM snapshots ORDER BY date").fetchall()]
        items = conn.execute("SELECT * FROM snapshot_items ORDER BY date, symbol").fetchall()
    by_date: dict = {}
    for it in items:
        by_date.setdefault(it["date"], []).append(dict(it))
    for s in snaps:
        s["items"] = by_date.get(s["date"], [])
        s["fx_rates"] = json.loads(s["fx_rates"]) if s.get("fx_rates") else {}
    return jsonify(snaps)


@app.delete("/api/snapshots/<date>")
def delete_snapshot(date: str):
    with connect() as conn:
        conn.execute("DELETE FROM snapshots WHERE date = ?", (date,))
    return "", 204


# ---- 配当実績（西暦年ごと） ----

# 配当にかかる税率 %（未入力時の標準）
# 日本株: 所得税15.315% + 住民税5%。米国株: 米国で10%源泉徴収後に日本で20.315% → 実質 28.28%
DEFAULT_TAX = {"JPY": 20.315}
DEFAULT_TAX_FOREIGN = round((1 - 0.9 * (1 - 0.20315)) * 100, 3)
DIV_EDITABLE = {"symbol": str, "name": str, "currency": str, "dps": float, "shares": float,
                "fx_rate": float, "tax_rate": float, "month": float}
DIV_NULLABLE = {"fx_rate", "tax_rate", "month"}


def fiscal_end_months(symbols) -> dict:
    """{銘柄コード(大文字): 決算期末の月 or None}。30日間 DB にキャッシュする."""
    symbols = {s.strip().upper() for s in symbols if s and s.strip()}
    out, stale = {}, set()
    now = now_jst()
    with connect() as conn:
        for sym in symbols:
            r = conn.execute("SELECT * FROM symbol_info WHERE symbol = ?", (sym,)).fetchone()
            if r and now - datetime.fromisoformat(r["fetched_at"]) < FISCAL_TTL:
                out[sym] = r["fiscal_end_month"]
            else:
                stale.add(sym)
    if stale:
        with ThreadPoolExecutor(max_workers=8) as pool:
            fetched = dict(zip(stale, pool.map(fetch_fiscal_end_month, stale)))
        with connect() as conn:
            for sym, month in fetched.items():
                conn.execute("INSERT OR REPLACE INTO symbol_info (symbol, fiscal_end_month, fetched_at)"
                             " VALUES (?, ?, ?)", (sym, month, now.isoformat()))
        out.update(fetched)
    return out


def dividend_months(fiscal_month):
    """配当月 = 決算期末の3か月後（期末配当）と9か月後（中間配当）。暦の順に並べる."""
    if not fiscal_month:
        return [None, None]
    return sorted((fiscal_month + k - 1) % 12 + 1 for k in (3, 9))


def _auto_month(conn, data: dict, year: int, exclude_id=None) -> None:
    """銘柄コードがあって受取月が未指定なら、その年にまだ使っていない配当月を入れる."""
    if not data.get("symbol") or data.get("month") is not None:
        return
    months = [m for m in dividend_months(fiscal_end_months([data["symbol"]]).get(data["symbol"].upper())) if m]
    if not months:
        return
    used = {r["month"] for r in conn.execute(
        "SELECT month FROM dividend_records WHERE year = ? AND UPPER(symbol) = ? AND id IS NOT ?",
        (year, data["symbol"].upper(), exclude_id))}
    data["month"] = next((m for m in months if m not in used), months[0])


def default_tax(currency: str) -> float:
    return DEFAULT_TAX.get(currency, DEFAULT_TAX_FOREIGN)


def _floor(v: Decimal) -> Decimal:
    return v.quantize(Decimal(1), rounding=ROUND_DOWN)


def net_dividend(dps: float, shares: float, fx: float, currency: str, tax_rate) -> int:
    """1回の支払いの手取り（円）。税金は税目ごとに1円未満を切り捨てる。

    標準税率: 所得税・復興特別所得税 15.315% と住民税 5% を別々に計算。
    外貨建ては先に米国の源泉 10% を引き、残りに国内の税をかける。
    標準以外の税率を入力した行は、その税率で計算した税額を1回だけ切り捨てる。
    """
    # float の誤差で切り捨て結果がずれないよう Decimal で計算する
    gross = _floor(Decimal(str(dps)) * Decimal(str(shares)) * Decimal(str(fx)))
    if tax_rate is not None and tax_rate != default_tax(currency):
        return int(gross - _floor(gross * Decimal(str(tax_rate)) / 100))
    base = gross if currency == "JPY" else gross - _floor(gross * Decimal("0.10"))
    return int(base - _floor(base * Decimal("0.15315")) - _floor(base * Decimal("0.05")))


def enrich_dividend(row, rates: dict) -> dict:
    d = dict(row)
    fx = d["fx_rate"] or (rates.get(d["currency"]) or {}).get("rate")
    tax = d["tax_rate"] if d["tax_rate"] is not None else default_tax(d["currency"])
    d["fx_used"] = fx
    d["tax_used"] = tax
    d["gross_native"] = d["dps"] * d["shares"]
    d["gross"] = d["gross_native"] * fx if fx else None          # 額面（円）
    d["net"] = (net_dividend(d["dps"], d["shares"], fx, d["currency"], d["tax_rate"])
                if fx else None)                                   # 手取り（円）
    return d


def _parse_dividend(data: dict) -> dict:
    out = {}
    for key, cast in DIV_EDITABLE.items():
        if key not in data:
            continue
        val = data[key]
        if cast is float:
            if val in (None, ""):
                if key in DIV_NULLABLE:
                    out[key] = None
                    continue
                val = 0
            try:
                val = float(val)
            except (TypeError, ValueError):
                abort(400, f"{key} は数値で入力してください")
        else:
            val = str(val).strip()
            if key == "currency":
                val = val.upper()
                if not (len(val) == 3 and val.isalpha()):
                    abort(400, "通貨は JPY / USD のような3文字で入力してください")
        out[key] = val
    if out.get("month") is not None:
        if out["month"] != int(out["month"]) or not 1 <= out["month"] <= 12:
            abort(400, "受取月は 1〜12 で入力してください")
        out["month"] = int(out["month"])
    return out


def _dividends_payload(conn) -> dict:
    rates = load_rates(conn)
    rows = [enrich_dividend(r, rates) for r in conn.execute(
        "SELECT * FROM dividend_records ORDER BY year, id").fetchall()]
    fiscal = {r["symbol"]: r["fiscal_end_month"] for r in conn.execute("SELECT * FROM symbol_info")}
    for r in rows:
        r["fiscal_end_month"] = fiscal.get(r["symbol"].strip().upper())
    # 年ごとの合計と累積
    years: dict = {}
    for r in rows:
        y = years.setdefault(r["year"], {"year": r["year"], "gross": 0.0, "net": 0.0, "count": 0})
        y["gross"] += r["gross"] or 0
        y["net"] += r["net"] or 0
        y["count"] += 1
    summary, cum_g, cum_n = [], 0.0, 0.0
    for y in sorted(years):
        cum_g += years[y]["gross"]
        cum_n += years[y]["net"]
        summary.append({**years[y], "cum_gross": cum_g, "cum_net": cum_n})
    return {"records": rows, "summary": summary, "rates": rates,
            "default_tax": {"JPY": DEFAULT_TAX["JPY"], "foreign": DEFAULT_TAX_FOREIGN}}


def _year(value) -> int:
    try:
        year = int(value)
    except (TypeError, ValueError):
        abort(400, "年は西暦の数字で指定してください")
    if not 1900 <= year <= 2200:
        abort(400, "年は西暦で指定してください")
    return year


@app.get("/api/dividends")
def list_dividends():
    with connect() as conn:
        return jsonify(_dividends_payload(conn))


@app.post("/api/dividends")
def add_dividend():
    body = request.get_json(force=True) or {}
    data = _parse_dividend(body)
    data["year"] = _year(body.get("year"))
    data.setdefault("symbol", "")
    data.setdefault("currency", default_currency(data["symbol"]) if data["symbol"] else "JPY")
    _fill_name(data)
    with connect() as conn:
        _auto_month(conn, data, data["year"])
    cols = ", ".join(data)
    marks = ", ".join("?" for _ in data)
    with connect() as conn:
        conn.execute(f"INSERT INTO dividend_records ({cols}) VALUES ({marks})", list(data.values()))
        return jsonify(_dividends_payload(conn)), 201


@app.post("/api/dividends/import")
def import_dividends():
    """保有銘柄（所持数 > 0）を、指定した年にまだ無い銘柄だけ追加する.

    配当は普通年2回なので1銘柄2行（期末配当・中間配当）にし、配当単価は年間配当の半分を入れておく。
    受取月は決算期末の3か月後と9か月後。
    """
    year = _year((request.get_json(force=True) or {}).get("year"))
    with connect() as conn:
        have = {r["symbol"].upper() for r in conn.execute(
            "SELECT symbol FROM dividend_records WHERE year = ?", (year,))}
        todo, seen = [], set()
        for h in conn.execute("SELECT * FROM holdings WHERE symbol != '' AND shares > 0 ORDER BY id"):
            sym = h["symbol"].strip().upper()
            if sym not in have and sym not in seen:
                seen.add(sym)
                todo.append(dict(h))
    fiscal = fiscal_end_months(h["symbol"] for h in todo)
    no_month = []
    with connect() as conn:
        for h in todo:
            months = dividend_months(fiscal.get(h["symbol"].strip().upper()))
            if months[0] is None:
                no_month.append(h["symbol"])
            for m in months:
                conn.execute("INSERT INTO dividend_records (year, symbol, name, currency, dps, shares, month)"
                             " VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (year, h["symbol"], h["name"], h["currency"], h["dividend_per_share"] / 2,
                              h["shares"], m))
        payload = _dividends_payload(conn)
    payload["added"] = len(todo)
    payload["no_month"] = no_month
    return jsonify(payload)


@app.put("/api/dividends/<int:rid>")
def update_dividend(rid: int):
    body = request.get_json(force=True) or {}
    data = _parse_dividend(body)
    if "year" in body:
        data["year"] = _year(body["year"])
    if not data:
        abort(400, "更新項目がありません")
    if data.get("symbol") and "currency" not in data:
        data["currency"] = default_currency(data["symbol"])
    if "symbol" in data:
        _fill_name(data)
    with connect() as conn:
        row = conn.execute("SELECT * FROM dividend_records WHERE id = ?", (rid,)).fetchone()
        if row is None:
            abort(404)
        # 銘柄コードを入れたときに受取月が空なら自動で入れる
        if "symbol" in data and "month" not in data and row["month"] is None:
            _auto_month(conn, data, data.get("year", row["year"]), exclude_id=rid)
    sets = ", ".join(f"{k} = ?" for k in data)
    with connect() as conn:
        cur = conn.execute(f"UPDATE dividend_records SET {sets} WHERE id = ?", [*data.values(), rid])
        if cur.rowcount == 0:
            abort(404)
        return jsonify(_dividends_payload(conn))


@app.delete("/api/dividends/<int:rid>")
def delete_dividend(rid: int):
    with connect() as conn:
        conn.execute("DELETE FROM dividend_records WHERE id = ?", (rid,))
        return jsonify(_dividends_payload(conn))


@app.errorhandler(400)
@app.errorhandler(404)
def handle_error(e):
    return jsonify({"error": e.description}), e.code


init_db()

if __name__ == "__main__":
    import os
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5050)), debug=True)
