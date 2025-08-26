# capture_search.py
import json, argparse
from pathlib import Path
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv
load_dotenv()

def ensure_dir(p: Path): p.mkdir(parents=True, exist_ok=True)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--screen", required=True, help="@ olmadan, ör: trthaber")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--scrolls", type=int, default=10)
    args = ap.parse_args()

    label  = args.label.strip()
    screen = args.screen.strip().lstrip("@")

    profile_state = Path("profiles")/label/"storage_state.json"
    out_dir = Path("captures")/label
    ensure_dir(out_dir)

    headers_out  = out_dir/f"{screen}_search_headers.json"
    reqtpl_out   = out_dir/f"{screen}_search_request_template.json"
    page1_out    = out_dir/f"{screen}_search_page1.json"

    captured_headers = {}
    captured_responses = []
    request_template = None

    def on_request(req):
        nonlocal request_template
        url = req.url
        if "/i/api/graphql/" in url and "SearchTimeline" in url:
            h = req.headers
            cookie = h.get("cookie") or h.get("Cookie") or ""
            captured_headers.update({
                "Authorization": h.get("authorization") or h.get("Authorization") or "",
                "x-csrf-token": h.get("x-csrf-token") or h.get("X-Csrf-Token") or "",
                "x-twitter-auth-type": h.get("x-twitter-auth-type") or "OAuth2Session",
                "x-twitter-active-user": h.get("x-twitter-active-user") or "yes",
                "User-Agent": "Mozilla/5.0",
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": f"https://x.com/search?q=from%3A{screen}&f=live",
                "Cookie": cookie,
                "Content-Type": "application/json",
                "Origin": "https://x.com",
            })
            method = req.method
            body = req.post_data
            variables = None
            features  = None
            if body:
                try:
                    js = json.loads(body)
                    variables = js.get("variables")
                    features  = js.get("features")
                except:
                    pass
            if request_template is None:
                request_template = {"method": method, "url": url, "variables": variables, "features": features}

    def on_response(resp):
        url = resp.url
        if "/i/api/graphql/" in url and "SearchTimeline" in url:
            try:
                captured_responses.append(resp.json())
            except:
                pass

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=args.headless)
        ctx = browser.new_context(storage_state=str(profile_state))
        page = ctx.new_page()
        page.on("request", on_request)
        page.on("response", on_response)

        search_url = f"https://x.com/search?q=from%3A{screen}&f=live"
        print(f"[i] Açılıyor: {search_url}")
        page.goto(search_url, wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        for _ in range(max(1, args.scrolls)):
            page.mouse.wheel(0, 3000)
            page.wait_for_timeout(1200)
        page.wait_for_timeout(1000)
        browser.close()

    if captured_responses:
        page1_out.write_text(json.dumps(captured_responses[0], ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[✓] İlk SearchTimeline JSON: {page1_out}")
    else:
        print("[!] SearchTimeline yanıtı yakalanamadı.")

    if captured_headers.get("Authorization"):
        headers_out.write_text(json.dumps(captured_headers, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[✓] Search headers: {headers_out}")
    else:
        print("[!] Authorization header yakalanamadı.")

    if request_template:
        reqtpl_out.write_text(json.dumps(request_template, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[✓] Search request template: {reqtpl_out}")
    else:
        print("[!] İstek şablonu yakalanamadı (scroll sayısını artırmayı deneyin).")

if __name__ == "__main__":
    main()