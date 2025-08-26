import os, json, time, argparse
from pathlib import Path
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()

def ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)

def read_storage_state(storage_path: Path):
    if not storage_path.exists():
        raise FileNotFoundError(f"Storage state bulunamadı: {storage_path}")
    with storage_path.open("r", encoding="utf-8") as f:
        return json.load(f)

def parse_cookie_value_from_header(cookie_header: str, name: str):
    if not cookie_header:
        return None
    parts = [p.strip() for p in cookie_header.split(";")]
    for p in parts:
        if "=" in p:
            k, v = p.split("=", 1)
            if k.strip() == name:
                return v.strip()
    return None

def extract_next_cursor_from_usertweets_json(data: dict):
    # UserTweets JSON'dan 'Bottom' cursor'ını bulmaya çalışır
    try:
        instructions = (
            data.get("data", {})
               .get("user", {})
               .get("result", {})
               .get("timeline_v2", {})
               .get("timeline", {})
               .get("instructions", [])
        )
        for ins in instructions:
            entries = ins.get("entries") or []
            for e in entries:
                content = e.get("content") or {}
                if content.get("entryType") == "TimelineTimelineCursor":
                    value = content.get("value")
                    ctype = content.get("cursorType")
                    if ctype in ("Bottom", "ShowMoreThreads") and value:
                        return value
        return None
    except Exception:
        return None

def main():
    parser = argparse.ArgumentParser(description="Capture UserTweets GraphQL call, extract headers, URL, variables, and first JSON.")
    parser.add_argument("--label", required=True, help="Profil etiketi (örn: main)")
    parser.add_argument("--screen", required=True, help="Hedef kullanıcı (örn: trthaber) @ olmadan")
    parser.add_argument("--headless", action="store_true", help="Tarayıcıyı görünmez çalıştır")
    parser.add_argument("--scrolls", type=int, default=6, help="Kaç kez scroll yapılacak")
    args = parser.parse_args()

    label = args.label.strip()
    screen = args.screen.strip().lstrip("@")
    profile_dir = Path("profiles") / label
    storage_path = profile_dir / "storage_state.json"
    out_dir = Path("captures") / label
    ensure_dir(out_dir)

    headers_out = out_dir / f"{screen}_headers.json"
    first_page_out = out_dir / f"{screen}_usertweets_page1.json"
    cursors_out = out_dir / f"{screen}_cursors.json"
    # YENİ: İstek şablonu (URL + method + variables + features)
    request_template_out = out_dir / f"{screen}_usertweets_request_template.json"

    state = read_storage_state(storage_path)

    captured_headers = {}
    captured_responses = []
    found_cursors = []
    request_template = None  # YENİ: İlk yakalanan UserTweets isteğinin şablonunu saklarız

    def on_request(req):
        nonlocal request_template
        url = req.url
        if "/i/api/graphql/" in url and "UserTweets" in url:
            # Header'ları toparla
            try:
                h = req.headers
                cookie_header = h.get("cookie", "") or h.get("Cookie", "")
                authorization = h.get("authorization", "") or h.get("Authorization", "")
                x_csrf = h.get("x-csrf-token", "") or h.get("X-Csrf-Token", "")
                x_auth_type = h.get("x-twitter-auth-type", "") or h.get("X-Twitter-Auth-Type", "")
                x_active_user = h.get("x-twitter-active-user", "") or h.get("X-Twitter-Active-User", "")

                auth_token = parse_cookie_value_from_header(cookie_header, "auth_token")
                ct0 = parse_cookie_value_from_header(cookie_header, "ct0")

                captured_headers.update({
                    "Authorization": authorization,
                    "x-csrf-token": x_csrf or ct0,
                    "x-twitter-auth-type": x_auth_type or "OAuth2Session",
                    "x-twitter-active-user": x_active_user or "yes",
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": f"https://x.com/{screen}",
                    "Cookie": cookie_header,
                })
            except Exception as e:
                print(f"[warn] Header yakalama hatası: {e}")

            # İstek şablonunu da yakalayalım (method, url, variables, features)
            try:
                method = req.method
                post_data = req.post_data  # POST ise JSON string döner; GET ise None olabilir
                variables = None
                features = None

                if post_data:
                    # Çoğunlukla POST + JSON: {"variables": {...}, "features": {...}, "fieldToggles": {...}}
                    try:
                        body = json.loads(post_data)
                        variables = body.get("variables")
                        features = body.get("features")
                    except Exception:
                        pass
                else:
                    # Bazı durumlarda GET query string içinde olabilir; burada basitçe URL'i saklamak yeterli
                    pass

                if request_template is None:
                    request_template = {
                        "method": method,
                        "url": url,
                        "variables": variables,
                        "features": features,
                    }
            except Exception as e:
                print(f"[warn] İstek şablonu ayrıştırma hatası: {e}")

    def on_response(resp):
        url = resp.url
        if "/i/api/graphql/" in url and "UserTweets" in url:
            try:
                data = resp.json()
                captured_responses.append(data)
                cursor = extract_next_cursor_from_usertweets_json(data)
                if cursor:
                    found_cursors.append(cursor)
            except Exception as e:
                print(f"[warn] Response JSON parse hatası: {e}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=args.headless)
        context = browser.new_context(storage_state=storage_path)
        page = context.new_page()

        page.on("request", on_request)
        page.on("response", on_response)

        url = f"https://x.com/{screen}"
        print(f"[i] Açılıyor: {url}")
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(2000)

        for _ in range(max(1, args.scrolls)):
            page.mouse.wheel(0, 3000)
            page.wait_for_timeout(1200)

        page.wait_for_timeout(1000)
        browser.close()

    # Çıktılar
    if captured_responses:
        with first_page_out.open("w", encoding="utf-8") as f:
            json.dump(captured_responses[0], f, ensure_ascii=False, indent=2)
        print(f"[✓] İlk UserTweets JSON kaydedildi: {first_page_out}")
    else:
        print("[!] Hiç UserTweets yanıtı yakalanamadı.")

    if captured_headers.get("Authorization"):
        with headers_out.open("w", encoding="utf-8") as f:
            json.dump(captured_headers, f, ensure_ascii=False, indent=2)
        print(f"[✓] Header set kaydedildi: {headers_out}")
    else:
        print("[!] Authorization header yakalanamadı.")

    # YENİ: İstek şablonunu da kaydedelim
    if request_template:
        with request_template_out.open("w", encoding="utf-8") as f:
            json.dump(request_template, f, ensure_ascii=False, indent=2)
        print(f"[✓] İstek şablonu kaydedildi: {request_template_out}")
    else:
        print("[i] İstek şablonu yakalanamadı (yine de headers + ilk sayfa JSON var).")

    if found_cursors:
        with cursors_out.open("w", encoding="utf-8") as f:
            json.dump({"cursors": found_cursors}, f, ensure_ascii=False, indent=2)
        print(f"[i] Bulunan cursor sayısı: {len(found_cursors)} — Kaydedildi: {cursors_out}")
    else:
        print("[i] Cursor bulunamadı (tek sayfa içerik ya da akış farklı).")

if __name__ == "__main__":
    main()