import os, json, time, argparse, urllib.parse
from pathlib import Path
from dotenv import load_dotenv
from pymongo import MongoClient, UpdateOne
from playwright.sync_api import sync_playwright

load_dotenv()

# ------------------------------
# Genel yardımcılar
# ------------------------------
def g(d, path, default=None):
    cur = d
    try:
        for k in path:
            cur = cur[k] if isinstance(k, int) else cur.get(k)
            if cur is None:
                return default
        return cur
    except Exception:
        return default

def read_storage_state_cookies(label: str):
    storage_path = Path("profiles")/label/"storage_state.json"
    cookies = {}
    if storage_path.exists():
        st = json.loads(storage_path.read_text(encoding="utf-8"))
        for c in st.get("cookies", []):
            dom = (c.get("domain") or "")
            if "x.com" in dom:
                cookies[c.get("name")] = c.get("value")
    return cookies

# ------------------------------
# Mongo
# ------------------------------
def get_mongo():
    uri = os.getenv("MONGO_URI", "mongodb://localhost:27017")
    dbn = os.getenv("MONGO_DB", "twitterx")
    ct  = os.getenv("MONGO_COL_TWEETS", "tweets")
    cu  = os.getenv("MONGO_COL_USERS", "users")
    cli = MongoClient(uri)
    db  = cli[dbn]
    return db[ct], db[cu]

def upsert(col, docs, id_field="_id"):
    ops=[]
    for d in docs:
        _id = d.get(id_field)
        if not _id: continue
        ops.append(UpdateOne({id_field:_id},{"$set":d},upsert=True))
    if not ops: return 0
    res = col.bulk_write(ops, ordered=False)
    return (res.upserted_count or 0)+(res.modified_count or 0)

# ------------------------------
# SearchTimeline JSON -> normalize
# ------------------------------
def extract_instructions_search(data):
    ins = g(data, ["data","search_by_raw_query","search_timeline","timeline","instructions"])
    if ins: return ins
    ins = g(data, ["data","search_by_raw_query","search_timeline","instructions"])
    if ins: return ins
    return []

def iter_items(instructions):
    for ins in instructions or []:
        for e in ins.get("entries") or []:
            content = e.get("content") or {}
            t = content.get("entryType") or content.get("itemContent", {}).get("itemType")
            if t == "TimelineTimelineItem":
                yield content
            elif t == "TimelineTimelineModule":
                for mi in content.get("items") or []:
                    m = mi.get("item", {}).get("content") or {}
                    mt = m.get("entryType") or m.get("itemContent", {}).get("itemType")
                    if mt == "TimelineTimelineItem":
                        yield m

def extract_next_cursor_search(data):
    for ins in extract_instructions_search(data):
        for e in ins.get("entries") or []:
            c = e.get("content") or {}
            if c.get("entryType") == "TimelineTimelineCursor" and c.get("cursorType") in ("Bottom","ShowMoreThreads"):
                v = c.get("value")
                if v: return v
    return None

def normalize_from_search(data):
    out = []
    for content in iter_items(extract_instructions_search(data)):
        item = g(content, ["itemContent"], {})
        tr = g(item, ["tweet_results","result"]) or g(item, ["tweet_results","result","tweet"])
        if not tr: continue
        legacy = g(tr, ["legacy"]) or g(tr, ["tweet","legacy"]) or {}
        if not legacy: continue

        tweet_id   = legacy.get("id_str") or g(tr, ["rest_id"])
        full_text  = legacy.get("full_text") or legacy.get("text")
        core_user   = g(tr, ["core","user_results","result"]) or g(tr, ["tweet","core","user_results","result"]) or {}
        user_legacy = g(core_user, ["legacy"], {})
        user_id     = user_legacy.get("id_str") or g(core_user, ["rest_id"])
        screen_name = user_legacy.get("screen_name")
        name        = user_legacy.get("name")
        verified    = bool(user_legacy.get("verified")) or bool(g(core_user, ["is_blue_verified"]))
        like_count    = legacy.get("favorite_count")
        reply_count   = legacy.get("reply_count")
        retweet_count = legacy.get("retweet_count")
        quote_count   = legacy.get("quote_count")
        view_count    = g(tr, ["views","count"]) or g(tr, ["tweet","views","count"])
        created_at = legacy.get("created_at")
        entities  = legacy.get("entities") or {}
        hashtags  = [h.get("text") for h in entities.get("hashtags", []) if h.get("text")]
        mentions  = [m.get("screen_name") for m in entities.get("user_mentions", []) if m.get("screen_name")]
        links     = entities.get("urls", [])

        if tweet_id:
            out.append({
                "_id": tweet_id,
                "tweet_id": tweet_id,
                "user_id": user_id,
                "screen_name": screen_name,
                "name": name,
                "verified": verified,
                "created_at": created_at,
                "text": full_text,
                "like_count": like_count,
                "reply_count": reply_count,
                "retweet_count": retweet_count,
                "quote_count": quote_count,
                "view_count": view_count,
                "hashtags": hashtags,
                "mentions": mentions,
                "links": links,
            })
    return out

# ------------------------------
# URL yardımcıları
# ------------------------------
def _get_qs_dict(url: str):
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    flat = {}
    for k, v in qs.items():
        flat[k] = v[0] if isinstance(v, list) and v else v
    return flat, parsed

def _set_qs(parsed, qs_dict: dict) -> str:
    new_qs = urllib.parse.urlencode(qs_dict, doseq=False)
    return urllib.parse.urlunparse((
        parsed.scheme, parsed.netloc, parsed.path,
        parsed.params, new_qs, parsed.fragment
    ))

def _compact_json(d: dict) -> str:
    return json.dumps(d or {}, separators=(",", ":"))

def _normalize_variables_for_cursor(vars_dict: dict, screen: str) -> dict:
    v = dict(vars_dict or {})
    if not v.get("rawQuery"):
        v["rawQuery"] = f"from:{screen}"
    if not v.get("querySource"):
        v["querySource"] = "typed_query"
    if not v.get("product"):
        v["product"] = "Latest"
    try:
        if int(v.get("count", 0)) <= 0:
            v["count"] = 20
    except Exception:
        v["count"] = 20
    return v

def _merge_cursor_into_url(base_url: str, screen: str, cursor: str) -> str:
    qs, parsed = _get_qs_dict(base_url)
    try:
        variables = json.loads(qs.get("variables") or "{}")
    except Exception:
        variables = {}
    try:
        features = json.loads(qs.get("features") or "{}")
    except Exception:
        features = {}
    try:
        field_toggles = json.loads(qs.get("fieldToggles") or "{}")
    except Exception:
        field_toggles = {}

    variables = _normalize_variables_for_cursor(variables, screen)
    variables["cursor"] = cursor

    qs["variables"] = _compact_json(variables)
    if features: 
        qs["features"] = _compact_json(features)
    if field_toggles:
        qs["fieldToggles"] = _compact_json(field_toggles)

    return _set_qs(parsed, qs)


# Playwright ile çağrı (requests yerine)
def call_search_with_playwright(label: str, headers_file: Path, template_file: Path, screen: str, cursor: str | None = None):

    storage_path = Path("profiles")/label/"storage_state.json"
    if not storage_path.exists():
        raise FileNotFoundError(f"Storage state yok: {storage_path}")

    headers = json.loads(headers_file.read_text(encoding="utf-8"))
    template = json.loads(template_file.read_text(encoding="utf-8"))
    base_url = template.get("url")
    if not base_url:
        raise ValueError("Template URL bulunamadı.")

    target_url = base_url if not cursor else _merge_cursor_into_url(base_url, screen, cursor)

    # Ekstra header'lar
    extra_headers = {}
    if headers.get("Authorization"):
        extra_headers["Authorization"] = headers["Authorization"]
    if headers.get("x-csrf-token"):
        extra_headers["x-csrf-token"] = headers["x-csrf-token"]
    extra_headers.setdefault("User-Agent", "Mozilla/5.0")
    extra_headers.setdefault("Accept", "*/*")
    extra_headers.setdefault("Accept-Language", "en-US,en;q=0.9")
    extra_headers.setdefault("x-twitter-active-user", headers.get("x-twitter-active-user","yes"))
    extra_headers.setdefault("x-twitter-auth-type", headers.get("x-twitter-auth-type","OAuth2Session"))
    extra_headers.setdefault("x-twitter-client-language", "en")
    extra_headers.setdefault("Referer", f"https://x.com/search?q=from%3A{screen}&f=live")
    extra_headers.setdefault("Origin", "https://x.com")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(storage_state=str(storage_path))
            context.set_extra_http_headers(extra_headers)

            resp = context.request.get(target_url, timeout=30_000)
            status = resp.status  # <-- DÜZELTME: property
            if status != 200:
                print(f"[err] HTTP {status} on GET SearchTimeline ({'page1' if not cursor else 'cursor'})")
                print("[dbg] GET url (first 700):", target_url[:700])
                try:
                    print("[dbg] Response text (first 700):", resp.text()[:700])
                except Exception:
                    pass
                # Playwright'ta raise_for_status yok; kendimiz exception fırlatıyoruz
                raise RuntimeError(f"HTTP {status} from X endpoint")

            data = resp.json()
            return data
        finally:
            browser.close()


#main
def main():
    ap = argparse.ArgumentParser(description="SearchTimeline (from:username) → Mongo (Playwright HTTP, cursor destekli)")
    ap.add_argument("--label", required=True)
    ap.add_argument("--screen", required=True)
    ap.add_argument("--pages", type=int, default=6)
    ap.add_argument("--sleep", type=float, default=1.0)
    args = ap.parse_args()

    label  = args.label.strip()
    screen = args.screen.strip().lstrip("@")
    cap_dir = Path("captures")/label
    headers_path = cap_dir/f"{screen}_search_headers.json"
    tpl_path     = cap_dir/f"{screen}_search_request_template.json"

    if not headers_path.exists() or not tpl_path.exists():
        raise FileNotFoundError("Headers veya request template yok. Önce capture_search.py çalıştırın.")

    col_tweets, col_users = get_mongo()

    print("[i] İlk sayfa (SearchTimeline) çağrılıyor (Playwright)...")
    data = call_search_with_playwright(label, headers_path, tpl_path, screen, cursor=None)
    tweets = normalize_from_search(data)
    n_t = upsert(col_tweets, tweets)

    #user upsert
    users = {}
    for t in tweets:
        if t.get("user_id"):
            users[t["user_id"]] = {
                "_id": t["user_id"], "user_id": t["user_id"],
                "screen_name": t.get("screen_name"), "name": t.get("name"),
                "verified": t.get("verified", False), "updated_at": int(time.time())
            }
    n_u = upsert(col_users, list(users.values()))
    print(f"[✓] Sayfa 1: tweets={n_t}, users={n_u}")

    cursor = extract_next_cursor_search(data)
    page = 2
    while cursor and page <= args.pages:
        time.sleep(args.sleep)
        print(f"[i] Sayfa {page} (cursor)...")
        data = call_search_with_playwright(label, headers_path, tpl_path, screen, cursor=cursor)
        tweets = normalize_from_search(data)
        n_t = upsert(col_tweets, tweets)
        users.clear()
        for t in tweets:
            if t.get("user_id"):
                users[t["user_id"]] = {
                    "_id": t["user_id"], "user_id": t["user_id"],
                    "screen_name": t.get("screen_name"), "name": t.get("name"),
                    "verified": t.get("verified", False), "updated_at": int(time.time())
                }
        n_u = upsert(col_users, list(users.values()))
        print(f"[✓] Sayfa {page}: tweets={n_t}, users={n_u}")
        cursor = extract_next_cursor_search(data)
        page += 1

    print("[✔] Tamam.")

if __name__ == "__main__":
    main()