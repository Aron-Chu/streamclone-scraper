import json
import urllib.request

def test_local_scraper():
    url = "http://localhost:8000/v2/scrape"
    headers = {"Content-Type": "application/json"}
    data = {
        "url": "https://example.com",
        "formats": ["html", "markdown"],
        "onlyMainContent": False
    }
    
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers=headers,
        method="POST"
    )
    
    print("Sending POST request to local scraper at http://localhost:8000/v2/scrape...")
    try:
        with urllib.request.urlopen(req, timeout=45) as response:
            res_data = json.loads(response.read().decode("utf-8"))
            if res_data.get("success"):
                print("\n[✔] SUCCESS: Scraper is working properly!")
                print("\n--- Extracted Markdown Snippet ---")
                print(res_data["data"]["markdown"][:500])
                print("----------------------------------")
            else:
                print("\n[✘] FAILED:", res_data.get("error"))
    except Exception as e:
        print("\n[✘] CONNECTION ERROR:", str(e))
        print("Make sure the scraper service is running locally on port 8000.")

if __name__ == "__main__":
    test_local_scraper()
