import os, json, time, argparse
from pathlib import Path
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

load_dotenv()

def ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)

def has_auth_cookie(context) -> bool:
    # X'e ait auth_token çerezi var mı?
    cookies = context.cookies("https://x.com")
    return any(c.get("name") == "auth_token" for c in cookies)

def wait_until_logged_in(context, page, timeout_ms=60000):
    """
    Girişin tamamlanmasını bekler.
    auth_token çerezi oluşursa veya /home'a gidilirse başarılı sayar.
    """
    start = time.monotonic()
    while (time.monotonic() - start) * 1000 < timeout_ms:
        try:
            if has_auth_cookie(context):
                return True
            if "x.com/home" in page.url and has_auth_cookie(context):
                return True
        except Exception:
            pass
        time.sleep(1.0)
    return False

def auto_login(page, username, password):
    """
    Kullanıcı adı/eposta + şifre ile otomatik giriş.
    Başarısız olursa False.
    """
    page.goto("https://x.com/login", wait_until="domcontentloaded")
    # Kullanıcı adı/eposta
    try:
        page.wait_for_selector('input[name="text"], input[autocomplete="username"]', timeout=15000)
        page.fill('input[name="text"], input[autocomplete="username"]', username)
        page.keyboard.press("Enter")
    except PWTimeout:
        return False
    # Şifre
    try:
        page.wait_for_selector('input[name="password"]', timeout=15000)
        page.fill('input[name="password"]', password)
        page.keyboard.press("Enter")
    except PWTimeout:
        return False
    # /home bekle (olmazsa 2FA vb. için manuelde tamamlanır)
    try:
        page.wait_for_url(lambda url: "x.com/home" in url, timeout=30000)
    except PWTimeout:
        pass
    return True

def save_storage_state(context, out_file: Path):
    # Çerez + localStorage dahil tüm storage state'i JSON'a döker
    state = context.storage_state()
    with out_file.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def read_cookie_from_storage(storage_path: Path, name: str, domain_contains: str = "x.com"):
    """
    storage_state.json içinden isimle çerez değeri al.
    """
    if not storage_path.exists():
        return None
    with storage_path.open("r", encoding="utf-8") as f:
        state = json.load(f)
    for c in state.get("cookies", []):
        if c.get("name") == name and domain_contains in (c.get("domain") or ""):
            return c.get("value")
    return None

def main():
    parser = argparse.ArgumentParser(description="Login to X and save storage state for a profile.")
    parser.add_argument("--label", required=True, help="Profil etiketi (örn: main, hesap1, hesap2)")
    parser.add_argument("--manual", action="store_true", help="Manuel giriş modunu zorla (otomatik yerine)")
    parser.add_argument("--headless", action="store_true", help="Tarayıcıyı arka planda (görünmez) çalıştır")
    args = parser.parse_args()

    label = args.label.strip()
    profile_dir = Path("profiles") / label
    ensure_dir(profile_dir)
    storage_path = profile_dir / "storage_state.json"
    session_info_path = profile_dir / "session_info.json"

    username = os.getenv("X_USERNAME")
    password = os.getenv("X_PASSWORD")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=args.headless)
        context = browser.new_context(storage_state=None)
        page = context.new_page()

        # Otomatik giriş dene
        if not args.manual and username and password:
            ok = auto_login(page, username, password)
            if not ok:
                print("[!] Otomatik giriş başarısız. Manuel moda geçiliyor...")
                args.manual = True

        # Manuel giriş akışı
        if args.manual or not (username and password):
            print("[i] Manuel giriş modu: Açılan pencereden X'e giriş yapın.")
            page.goto("https://x.com/login", wait_until="domcontentloaded")
            print("[i] Giriş yaptığınızda bu konsola geri dönün, script kontrol edecek.")

        # Giriş tamamlandı mı?
        logged_in = wait_until_logged_in(context, page, timeout_ms=120000)
        if not logged_in:
            print("[!] Giriş zaman aşımına uğradı veya başarısız oldu.")
            browser.close()
            return

        # Storage state'i kaydet
        save_storage_state(context, storage_path)
        print(f"[i] Giriş başarılı. Profil durumu kaydedildi: {storage_path}")

        # Tarayıcı kapatmadan ÖNCE bir bekleme ekleyelim (opsiyonel, güvenlik için)
        time.sleep(0.3)
        browser.close()

    # ====== ÖNEMLİ FARK ======
    # Cookie bilgilerini context'ten DEĞİL, storage_state.json'dan okuyoruz:
    ct0 = read_cookie_from_storage(storage_path, "ct0")
    auth_token = read_cookie_from_storage(storage_path, "auth_token")

    session_info = {
        "label": label,
        "ct0": ct0,
        "auth_token_present": bool(auth_token),
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with session_info_path.open("w", encoding="utf-8") as f:
        json.dump(session_info, f, ensure_ascii=False, indent=2)

    print(f"[✓] Oturum bilgisi kaydedildi: {session_info_path}")
    print(f"[i] ct0: {ct0}, auth_token_present: {bool(auth_token)}")

if __name__ == "__main__":
    main()