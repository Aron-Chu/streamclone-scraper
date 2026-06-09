import asyncio
import os
from playwright.async_api import async_playwright
from playwright_stealth import Stealth

# Extract proxy config from environment (Premium credentials)
PROXY_SERVER = os.environ.get("PROXY_SERVER", "http://proxy.flameproxies.com:8989")
PROXY_USERNAME = os.environ.get("PROXY_USERNAME", "flm39b7eca5-package-premium")
PROXY_PASSWORD = os.environ.get("PROXY_PASSWORD", "e0a06860")

proxy_config = {
    "server": PROXY_SERVER,
    "username": PROXY_USERNAME,
    "password": PROXY_PASSWORD
}

async def test_config(browser_type="webkit", use_stealth=False, ua=None, headless=True, use_gpu_args=False):
    print(f"\nTesting: browser={browser_type}, stealth={use_stealth}, headless={headless}, UA={ua is not None}, use_gpu_args={use_gpu_args}")
    
    async with async_playwright() as p:
        if browser_type == "webkit":
            launcher = p.webkit
        elif browser_type == "chromium":
            launcher = p.chromium
        else:
            launcher = p.firefox
            
        launch_args = []
        if browser_type == "chromium":
            if use_gpu_args:
                launch_args = [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                ]
            else:
                launch_args = [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ]
                
        try:
            browser = await launcher.launch(headless=headless, args=launch_args)
            
            context_args = {
                "viewport": {"width": 1280, "height": 800},
                "proxy": proxy_config
            }
            if ua:
                context_args["user_agent"] = ua
                
            context = await browser.new_context(**context_args)
            
            if use_stealth:
                stealth = Stealth()
                await stealth.apply_stealth_async(context)
                
            page = await context.new_page()
            
            url = "https://twitchtracker.com/ludwig/streams"
            print(f"Navigating to {url}...")
            response = await page.goto(url, wait_until="load", timeout=30000)
            
            # Wait 8 seconds
            await page.wait_for_timeout(8000)
            
            html = await page.content()
            status = response.status if response else "No Response"
            print(f"Response status: {status}")
            
            is_cf = "cloudflare" in html.lower() or "just a moment" in html.lower() or "turnstile" in html.lower()
            is_table = "streams-table" in html or "table-responsive" in html
            
            print(f"Cloudflare challenge page? {is_cf}")
            print(f"Contains streams table? {is_table}")
            
            if is_table:
                print(f"[✔] SUCCESSFUL BYPASS WITH {browser_type}!")
                return True
            else:
                print(f"[✘] BLOCKED OR FAILED WITH {browser_type}")
                return False
                
        except Exception as e:
            print(f"[✘] ERROR: {str(e)}")
            return False
        finally:
            # We wrap it in try-except in case browser wasn't created
            try:
                await context.close()
            except:
                pass
            try:
                await browser.close()
            except:
                pass

async def main():
    webkit_ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15"
    chrome_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    
    # 1. Webkit Headless + UA
    print("--- Webkit Headless Test ---")
    success = await test_config(browser_type="webkit", use_stealth=False, ua=webkit_ua, headless=True)
    if success: return
    
    # 2. Webkit Headful + UA
    print("--- Webkit Headful Test ---")
    success = await test_config(browser_type="webkit", use_stealth=False, ua=webkit_ua, headless=False)
    if success: return
    
    # 3. Chromium Headful (with GPU args, no --disable-gpu)
    print("--- Chromium Headful with GPU Test ---")
    success = await test_config(browser_type="chromium", use_stealth=True, ua=chrome_ua, headless=False, use_gpu_args=True)
    if success: return

if __name__ == "__main__":
    asyncio.run(main())
