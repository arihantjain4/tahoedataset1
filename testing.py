"""Test Unpaywall API with a sample DOI."""
import requests

doi = "10.1016/S2213-8587(25)00398-5"
email = "ajcocelec@gmail.com"

url = f"https://api.unpaywall.org/v2/{doi}"
params = {"email": email}

print(f"Fetching Unpaywall data for DOI: {doi}")
resp = requests.get(url, params=params)
print(f"Status: {resp.status_code}")

if resp.ok:
    data = resp.json()
    print(f"\nTitle: {data.get('title')}")
    print(f"DOI: {data.get('doi')}")
    print(f"Is OA: {data.get('is_oa')}")
    print(f"OA Status: {data.get('oa_status')}")
    print(f"Journal: {data.get('journal_name')}")
    print(f"Publisher: {data.get('publisher')}")
    print(f"Year: {data.get('year')}")
    print(f"Published date: {data.get('published_date')}")

    best = data.get("best_oa_location")
    if best:
        print(f"\nBest OA Location:")
        print(f"  URL: {best.get('url')}")
        print(f"  PDF URL: {best.get('url_for_pdf')}")
        print(f"  License: {best.get('license')}")
        print(f"  Version: {best.get('version')}")
        print(f"  Host type: {best.get('host_type')}")
    else:
        print("\nNo OA location found.")

    oa_locs = data.get("oa_locations", [])
    print(f"\nTotal OA locations: {len(oa_locs)}")
    for i, loc in enumerate(oa_locs):
        print(f"  [{i}] {loc.get('host_type')} - {loc.get('url')}")
else:
    print(f"Error: {resp.text}")
