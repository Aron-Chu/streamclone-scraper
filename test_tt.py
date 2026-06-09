import json
import urllib.request

def check_twitch_tracker():
    url = "http://localhost:8000/v2/scrape"
    headers = {"Content-Type": "application/json"}
    data = {
        "url": "https://twitchtracker.com/ludwig/streams",
        "formats": ["html"],
        "onlyMainContent": False
    }
    
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers=headers,
        method="POST"
    )
    
    try:
        with urllib.request.urlopen(req, timeout=45) as response:
            res_data = json.loads(response.read().decode("utf-8"))
            if res_data.get("success"):
                html = res_data["data"]["html"]
                print(f"Scrape succeeded! HTML length: {len(html)}")
                
                # Check for Cloudflare indicators
                is_cf = "cloudflare" in html.lower() or "just a moment" in html.lower()
                print(f"Contains Cloudflare challenge? {is_cf}")
                
                # Check for streams table indicators
                is_table = "streams-table" in html or "table-responsive" in html
                print(f"Contains Streams Table? {is_table}")
                
                # Print first 500 characters
                print("\n--- HTML Snippet ---")
                print(html[:1000])
                print("--------------------")
            else:
                print("Failed to scrape:", res_data.get("error"))
    except Exception as e:
        print("Connection error:", str(e))

if __name__ == "__main__":
    check_twitch_tracker()
