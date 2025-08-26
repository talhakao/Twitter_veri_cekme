import os, json, time, argparse, urllib.parse
from pathlib import Path
from dotenv import load_dotenv
import requests
from pymongo import MongoClient, UpdateOne

load_dotenv()

# ------------------------------
# Mongo bağlantısı
# ------------------------------
def get_mongo():
    uri = os.getenv("MONGO_URI", "mongodb://localhost:27017")
    db_name = os.getenv("MONGO_DB", "twitterx")
    col_tweets = os.getenv("MONGO_COL_TWEETS", "tweets")
    col_users  = os.getenv("MONGO_COL_USERS", "users")
    client = MongoClient(uri)
    db = client[db_name]
    return db[col_tweets], db[col_users]

# ------------------------------
# Yardımcılar
# ------------------------------
def g(d, path, default=None):
    cur = d
    try:
        for k in path:
            if isinstance(k, int):
                cur = cur[k]
            else:
                cur = cur.get(k)
            if cur is None:
                return default
        return cur
    except Exception:
        return default

def read_storage_ct0_auth(label: str):
    """profiles/<label>/storage_state.json içinden ct0 ve auth_token'ı oku."""
    storage_path = Path("profiles") / label / "storage_state.json"
    ct0 = None
    auth = None
    if storage_path.exists():
        state = json.loads(storage_path.read_text(encoding="utf-8"))
        for c in state.get("cookies", []):
            if c.get("name") == "ct0" and "x.com" in (c.get("domain") or ""):
                ct0 = c.get("value")
            if c.get("name") == "auth_token" and "x.com" in (c.get("domain") or ""):
                auth = c.get("value")
    return ct0, auth

def ensure_csrf_cookie_coherence(headers: dict, label: str):
    """
    x-csrf-token başlığı ile ct0 çerezi uyumlu olsun; eksikler storage_state'ten tamamlanır.
    """
    cookie = headers.get("Cookie") or headers.get("cookie") or ""
    cookie_parts = [p.strip() for p in cookie.split(";") if p.strip()]
    cookie_dict = {}
    for p in cookie_parts:
        if "=" in p:
            k, v = p.split("=", 1)
            cookie_dict[k.strip()] = v.strip()

    prof_ct0, prof_auth = read_storage_ct0_auth(label)
    if "ct0" not in cookie_dict and prof_ct0:
        cookie_dict["ct0"] = prof_ct0
    if "auth_token" not in cookie_dict and prof_auth:
        cookie_dict["auth_token"] = prof_auth

    headers["Cookie"] = "; ".join([f"{k}={v}" for k, v in cookie_dict.items()])
    if not headers.get("x-csrf-token") and cookie_dict.get("ct0"):
        headers["x-csrf-token"] = cookie_dict["ct0"]

    headers.setdefault("Content-Type", "application/json")
    headers.setdefault("User-Agent", "Mozilla/5.0")
    headers.setdefault("Accept", "*/*")
    headers.setdefault("Accept-Language", "en-US,en;q=0.9")
    headers.setdefault("Origin", "https://x.com")
    headers.setdefault("Referer", "https://x.com/")
    return headers

def parse_query_vars_features_from_url(url: str):
    """GET URL'si içindeki variables/features JSON'larını çöz."""
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    def _load_json_param(name):
        val_list = qs.get(name)
        if not val_list:
            return None
        try:
            return json.loads(val_list[0])
        except Exception:
            return None
    return _load_json_param("variables"), _load_json_param("features")

# ------------------------------
# Çoklu şema: instructions & item iteratörleri
# ------------------------------
def extract_instructions_usertweets(data: dict):
    # 1) timeline_v2
    ins = g(data, ["data", "user", "result", "timeline_v2", "timeline", "instructions"])
    if ins:
        return ins
    # 2) timeline (v1)
    ins = g(data, ["data", "user", "result", "timeline", "instructions"])
    if ins:
        return ins
    return []

def iter_timeline_items_from_instructions(instructions):
    for ins in instructions or []:
        entries = ins.get("entries") or []
        for e in entries:
            content = e.get("content") or {}
            entry_type = content.get("entryType") or content.get("itemContent", {}).get("itemType")
            if entry_type == "TimelineTimelineItem":
                yield content
            elif entry_type == "TimelineTimelineModule":
                for mi in content.get("items") or []:
                    m_content = mi.get("item", {}).get("content") or {}
                    m_entry_type = m_content.get("entryType") or m_content.get("itemContent", {}).get("itemType")
                    if m_entry_type == "TimelineTimelineItem":
                        yield m_content

def extract_next_cursor(data: dict):
    """Çoklu şema ile 'Bottom' / 'ShowMoreThreads' cursor'ını bul."""
    instructions = extract_instructions_usertweets(data)
    for ins in instructions:
        for e in ins.get("entries") or []:
            content = e.get("content") or {}
            if content.get("entryType") == "TimelineTimelineCursor" and content.get("cursorType") in ("Bottom", "ShowMoreThreads"):
                val = content.get("value")
                if val:
                    return val
    return None

# ------------------------------
# Normalize: UserTweets JSON -> tweet listesi
# ------------------------------
def normalize_tweets_from_usertweets(data):
    out = []

    errs = data.get("errors")
    if errs:
        print(f"[warn] response.errors: {errs}")

    instructions = extract_instructions_usertweets(data)
    if not instructions:
        print("[warn] instructions boş. Şema bulunamadı.")
        return out

    for content in iter_timeline_items_from_instructions(instructions):
        item = g(content, ["itemContent"], {})
        tweet_results = g(item, ["tweet_results", "result"]) or g(item, ["tweet_results", "result", "tweet"])
        if not tweet_results:
            continue

        legacy = g(tweet_results, ["legacy"]) or g(tweet_results, ["tweet", "legacy"]) or {}
        if not legacy:
            continue

        tweet_id   = legacy.get("id_str") or g(tweet_results, ["rest_id"])
        full_text  = legacy.get("full_text") or legacy.get("text")

        core_user   = g(tweet_results, ["core", "user_results", "result"]) or g(tweet_results, ["tweet", "core", "user_results", "result"]) or {}
        user_legacy = g(core_user, ["legacy"], {})
        user_id     = user_legacy.get("id_str") or g(core_user, ["rest_id"])
        screen_name = user_legacy.get("screen_name")
        name        = user_legacy.get("name")
        verified    = bool(user_legacy.get("verified")) or bool(g(core_user, ["is_blue_verified"]))

        like_count    = legacy.get("favorite_count")
        reply_count   = legacy.get("reply_count")
        retweet_count = legacy.get("retweet_count")
        quote_count   = legacy.get("quote_count")
        view_count    = g(tweet_results, ["views", "count"]) or g(tweet_results, ["tweet", "views", "count"])

        in_reply_to_status_id = legacy.get("in_reply_to_status_id_str")
        quoted_status_id      = g(tweet_results, ["quoted_status_result", "result", "legacy", "id_str"])

        entities  = legacy.get("entities") or {}
        hashtags  = [h.get("text") for h in entities.get("hashtags", []) if h.get("text")]
        mentions  = [m.get("screen_name") for m in entities.get("user_mentions", []) if m.get("screen_name")]
        links     = entities.get("urls", [])
        created_at = legacy.get("created_at")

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
                "in_reply_to_status_id": in_reply_to_status_id,
                "quoted_status_id": quoted_status_id,
                "hashtags": hashtags,
                "mentions": mentions,
                "links": links,
            })

    if not out:
        print("[warn] normalize_tweets_from_usertweets: 0 çıktı (TimelineTimelineItem bulunamadı).")
    return out

# ------------------------------
# Mongo upsert yardımcıları
# ------------------------------
def upsert_users_from_tweets(col_users, tweets):
    ops = []
    for t in tweets:
        if not t.get("user_id"):
            continue
        ops.append(UpdateOne(
            {"_id": t["user_id"]},
            {"$set": {
                "user_id": t["user_id"],
                "screen_name": t.get("screen_name"),
                "name": t.get("name"),
                "verified": t.get("verified", False),
                "updated_at": int(time.time())
            }},
            upsert=True
        ))
    if not ops:
        return 0
    res = col_users.bulk_write(ops, ordered=False)
    return (res.upserted_count or 0) + (res.modified_count or 0)

def upsert_tweets(col_tweets, tweets):
    ops = []
    for t in tweets:
        _id = t.get("_id")
        if not _id:
            continue
        ops.append(UpdateOne({"_id": _id}, {"$set": t}, upsert=True))
    if not ops:
        return 0
    res = col_tweets.bulk_write(ops, ordered=False)
    return (res.upserted_count or 0) + (res.modified_count or 0)

# ------------------------------
# GraphQL çağrısı (GET ve POST fallback)
# ------------------------------
def call_usertweets(headers, template, label, cursor=None):
    """
    1) Template'deki method ile dener (GET/POST).
    2) 403 olursa GET→POST fallback: URL'deki variables/features parse edilir ve body ile POST edilir.
    """
    headers = ensure_csrf_cookie_coherence(dict(headers), label)

    url       = template.get("url")
    method    = (template.get("method") or "GET").upper()
    variables = template.get("variables")
    features  = template.get("features")

    # Cursor → variables'a (kopya alarak) bas
    vars_copy = json.loads(json.dumps(variables)) if variables is not None else None
    if vars_copy is not None and cursor:
        vars_copy["cursor"] = cursor

    def _post(u, vars_obj, feats_obj):
        body = {"variables": vars_obj or {}, "features": feats_obj or {}}
        return requests.post(u, headers=headers, json=body, timeout=30)

    def _get(u):
        return requests.get(u, headers=headers, timeout=30)

    try:
        if method == "POST" and (vars_copy is not None or features is not None):
            resp = _post(url, vars_copy, features)
        else:
            resp = _get(url)
        resp.raise_for_status()
        return resp.json()
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 403:
            url_vars, url_feats = parse_query_vars_features_from_url(url)
            base_vars  = vars_copy if vars_copy is not None else url_vars
            base_feats = features  if features  is not None else url_feats
            if base_vars is not None and cursor and "cursor" not in base_vars:
                base_vars["cursor"] = cursor
            url_no_query = url.split("?", 1)[0]
            resp2 = _post(url_no_query, base_vars, base_feats)
            resp2.raise_for_status()
            return resp2.json()
        else:
            raise

# ------------------------------
# Ana akış
# ------------------------------
def main():
    parser = argparse.ArgumentParser(description="UserTweets'i requests ile çek ve Mongo'ya yaz (403'te POST fallback).")
    parser.add_argument("--label", required=True, help="capture klasörü etiketi (örn: main)")
    parser.add_argument("--screen", required=True, help="kullanıcı (örn: trthaber)")
    parser.add_argument("--pages", type=int, default=3, help="en fazla kaç sayfa çekilecek")
    parser.add_argument("--sleep", type=float, default=1.2, help="sayfalar arası bekleme (sn)")
    args = parser.parse_args()

    label  = args.label.strip()
    screen = args.screen.strip().lstrip("@")
    cap_dir = Path("captures") / label

    headers_path  = cap_dir / f"{screen}_headers.json"
    template_path = cap_dir / f"{screen}_usertweets_request_template.json"
    page1_fallback = cap_dir / f"{screen}_usertweets_page1.json"

    if not headers_path.exists():
        raise FileNotFoundError(f"Header dosyası yok: {headers_path}")
    if not template_path.exists():
        raise FileNotFoundError(f"İstek şablonu yok: {template_path}")

    headers  = json.loads(headers_path.read_text(encoding="utf-8"))
    template = json.loads(template_path.read_text(encoding="utf-8"))

    col_tweets, col_users = get_mongo()

    total_pages = 0
    total_upserts = 0

    # 1) İlk sayfa
    print("[i] İlk sayfa çağrılıyor...")
    try:
        data = call_usertweets(headers, template, label, cursor=None)
    except Exception as e:
        print(f"[warn] requests ile ilk çağrı başarısız: {e}")
        if page1_fallback.exists():
            print("[i] Fallback: capture alınan ilk JSON Mongo'ya yazılıyor...")
            data = json.loads(page1_fallback.read_text(encoding="utf-8"))
        else:
            raise

    tweets = normalize_tweets_from_usertweets(data)
    n_users  = upsert_users_from_tweets(col_users, tweets)
    n_tweets = upsert_tweets(col_tweets, tweets)
    print(f"[✓] Sayfa 1: tweets upsert={n_tweets}, users upsert={n_users}")
    total_pages  += 1
    total_upserts += n_tweets

    # 2) Cursor ile sayfalama
    cursor = extract_next_cursor(data)
    page_no = 2

    while cursor and page_no <= max(1, args.pages):
        time.sleep(args.sleep)
        print(f"[i] Sayfa {page_no} çağrılıyor... cursor={cursor[:12]}...")
        try:
            data = call_usertweets(headers, template, label, cursor=cursor)
        except Exception as e:
            print(f"[warn] Sayfa {page_no} istek hatası: {e}")
            break

        tweets = normalize_tweets_from_usertweets(data)
        n_users  = upsert_users_from_tweets(col_users, tweets)
        n_tweets = upsert_tweets(col_tweets, tweets)
        print(f"[✓] Sayfa {page_no}: tweets upsert={n_tweets}, users upsert={n_users}")
        total_pages  += 1
        total_upserts += n_tweets

        cursor = extract_next_cursor(data)
        page_no += 1

    print(f"[✔] Tamamlandı. Toplam sayfa: {total_pages}, toplam tweet upsert: {total_upserts}")

if __name__ == "__main__":
    main()