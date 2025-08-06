import asyncio
import aiohttp
import json
import pandas as pd
from typing import Dict, List
import logging
import ssl
import certifi
from aiohttp import TCPConnector
from datetime import datetime
import re
from urllib.parse import urlparse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def rank_url(url, snippet, brand, subcategory):
    domain = urlparse(url).netloc.lower()
    brand = brand.lower().replace(" ", "")
    score = 0

    if domain.endswith(".co.in"):
        score += 120
    elif domain.endswith(".in"):
        score += 100
    elif domain.endswith(".com"):
        score += 50
    else:
        score += 20

    if brand in domain.replace("-", "").replace(".", ""):
        score += 70

    if any(x in snippet.lower() for x in ['₹', '+91', 'india', 'delhi', 'mumbai']):
        score += 30

    if brand in snippet.lower():
        score += 15
    subcategory = subcategory.replace("-", "").lower().strip()
    if subcategory in snippet.lower().replace("-", "").replace(" ", ""):
        score += 10

    return score


async def is_indian_html(url: str, session: aiohttp.ClientSession) -> bool:
    try:
        async with session.get(url, timeout=10) as resp:
            if resp.status == 200:
                html = await resp.text()
                html = html.lower()
                if any(keyword in html for keyword in [
                    '₹', '+91', 'india', 'gst', 'pan',
                    'mumbai', 'delhi', 'gurgaon', 'noida', 'pune',
                    'bengaluru', 'bangalore', 'kolkata', 'hyderabad', 'chennai', 'surat']):
                    return True
    except Exception as e:
        logger.warning(f"Couldn't fetch {url} for India check: {e}")
    return False


async def is_strong_match_result(url: str, snippet: str, brand_name: str, session: aiohttp.ClientSession) -> bool:
    url = url.lower()
    snippet = snippet.lower()
    brand_clean = brand_name.lower().replace(" ", "").replace("-", "").replace("_", "")
    domain = url.replace("https://", "").replace("http://", "").split("/")[0].split('?')[0]
    domain_clean = re.sub(r'\W+', '', domain)

    if any(bad in url for bad in ['.gov', '.edu', 'usda.gov', 'who.int', 'zoominfo.com', 'justdial.com']):
        return False
    if any(mp in url for mp in ['myntra.com', 'amazon.in', 'flipkart.com', 'nykaa.com', 'ajio.com', 'snapdeal.com']):
        return False
    if "instagram.com" in url and any(x in url for x in ["/p/", "/reel/", "/reels/", "/stories/"]):
        return False

    indian_signals = [
        '₹', '+91', 'india', 'indian',
        'delhi', 'mumbai', 'bangalore', 'pune', 'noida', 'gurgaon',
        'kolkata', 'chennai', 'hyderabad', 'ahmedabad', 'surat', 'jaipur', 'lucknow']
    has_indian_snippet = any(x in snippet for x in indian_signals)
    has_indian_domain = any(x in url for x in ['.in', '.co.in', '.org.in', '.net.in', '/in/'])

    domain_left = domain.split('.')[0]
    if brand_clean in domain_clean or brand_clean in domain_left:
        if ".in" in url:
            return True
        if has_indian_snippet or has_indian_domain:
            return True
        if any(x in url for x in [".com", ".net", ".org"]):
            return await is_indian_html(url, session)

    if ".com" in url and any(term in domain for term in ['software', 'solutions', 'cloud', 'consulting', 'ai']):
        if not await is_indian_html(url, session):
            return False

    return False


class SimpleBrandVerifier:
    def __init__(self, openai_api_key: str, tavily_api_key: str):
        self.openai_api_key = openai_api_key
        self.tavily_api_key = tavily_api_key
        self.session = None
        self.current_subcategory = ""

        self.sublabels = {
            'roadster': 'myntra', 'here&now': 'myntra', 'hrx by hrithik roshan': 'myntra',
            'mast & harbour': 'myntra', 'all about you': 'myntra', 'kook n keech': 'myntra',
            'stylecast': 'myntra', 'r.code by the roadster life co.': 'myntra',
            'rangmanch by pantaloons': 'pantaloons'
        }

        self.exclude_domains = ['myntra.com', 'amazon.in', 'flipkart.com', 'nykaa.com', 'ajio.com', 'snapdeal.com']

    async def __aenter__(self):
        ssl_context = ssl.create_default_context(cafile=certifi.where())
        self.session = aiohttp.ClientSession(connector=TCPConnector(ssl=ssl_context))
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.session:
            await self.session.close()

    async def search_tavily(self, query: str) -> List[Dict]:
        url = "https://api.tavily.com/search"
        payload = {
            "api_key": self.tavily_api_key,
            "query": query,
            "max_results": 8,
            "exclude_domains": self.exclude_domains
        }
        logger.info(f"🔍 Tavily query: {query}")
        try:
            async with self.session.post(url, json=payload) as response:
                if response.status == 200:
                    data = await response.json()
                    results = data.get("results", [])
                    logger.info(f"📦 Tavily returned {len(results)} results.")
                    for i, res in enumerate(results[:3], 1):
                        logger.info(f"{i}. {res.get('url', '')[:80]} — {res.get('content', '')[:100]}")
                    return results
                else:
                    logger.error(f"Tavily API error: {response.status}")
        except Exception as e:
            logger.error(f"Tavily search failed: {e}")
        return []

    async def analyze_with_openai(self, brand_name: str, search_results: List[Dict]) -> Dict:
        prompt = f"""
You are a brand verification assistant.

Your task is to identify the official web presence of the brand "{brand_name}" in the subcategory "{self.current_subcategory}" by analyzing the search results provided below.

Search Results:
{json.dumps(search_results, indent=2)}

Rules:
1. Your top priority is to find the **official website** of the brand (NOT Amazon, Flipkart, Myntra, etc.).
2. If the website is not clearly official, check if an **official LinkedIn profile** exists.
3. If LinkedIn is not found, fallback to the **official Instagram handle**.
4. Return only ONE valid result, preferably in this order:
   - Website (official)
   - LinkedIn (official brand/company page)
   - Instagram (official brand profile)
5. If the brand is a sublabel/private label (e.g., owned by another company), mark it as such.
6. If a domain is '.com' but contains Indian signals (like ₹, +91, “India”, or Indian cities), treat it as Indian and acceptable.
7. Be very conservative — only return results you're at least **70% confident** are official.
8. Do **NOT** return marketplaces or aggregator links.

Return your answer as a JSON object, strictly in this format:

{{
  "website": "https://example.com" or null,
  "linkedin": "https://linkedin.com/company/example" or null,
  "instagram": "https://instagram.com/example" or null,
  "confidence": 0.0 to 1.0
}}
"""
        try:
            async with self.session.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.openai_api_key}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": "gpt-4o",
                    "messages": [
                        {"role": "system", "content": "You are a brand verification expert. Return only valid JSON."},
                        {"role": "user", "content": prompt}
                    ],
                    "temperature": 0.1,
                    "max_tokens": 300
                }
            ) as response:
                if response.status == 200:
                    content = (await response.json())['choices'][0]['message']['content']
                    try:
                        return json.loads(content)
                    except:
                        match = re.search(r'```json\n(.*?)\n```', content, re.DOTALL)
                        return json.loads(match.group(1)) if match else self.fallback_result(brand_name, "Invalid JSON")
        except Exception as e:
            logger.error(f"OpenAI error: {e}")
        return self.fallback_result(brand_name, "OpenAI failure")

    def fallback_result(self, brand_name: str, reason: str) -> Dict:
        return {
            "website": None,
            "instagram": None,
            "linkedin": None,
            "confidence": 0.1,
            "is_sublabel": brand_name.lower() in self.sublabels,
            "reasoning": f"Fallback: {reason}"
        }
    
    

    async def verify_brand(self, brand_name: str) -> Dict:
        brand_clean = brand_name.lower().replace(" ", "").replace("-", "").replace("_", "")
        subcategory = getattr(self, "current_subcategory", "")

        if brand_clean in self.sublabels:
            return {
                "website": None,
                "instagram": None,
                "linkedin": None,
                "confidence": 0.95,
                "is_sublabel": True,
                "reasoning": f"Known sublabel of {self.sublabels[brand_clean]}"
            }
        subcategory = getattr(self, "current_subcategory", "")
        subcategory_query = subcategory.replace("-", "").replace(" ", "")
        queries = [
            f"{brand_name} {subcategory_query} official website",
            f"{brand_name} website",
            f"{brand_name} site"
        ]

        all_results = []
        for query in queries:
            search_results = await self.search_tavily(query)
            if search_results:
                all_results = search_results
                break

        if not all_results:
            return self.fallback_result(brand_name, "No Tavily results")

        valid_urls = []
        for result in all_results:
            url, snippet = result.get("url", ""), result.get("content", "")
            if await is_strong_match_result(url, snippet, brand_name, self.session):
                valid_urls.append((url, snippet))

        tavily_result = None

        if valid_urls:
            subcategory_cleaned = subcategory.replace("-", "").strip()
            ranked = sorted(
                valid_urls,
                key=lambda x: rank_url(x[0], x[1], brand_name, subcategory_cleaned),
                reverse=True
            )

            best_url, best_snippet = ranked[0]
            domain = best_url.lower()

            indian_signals = ['₹', '+91', 'india', 'delhi', 'mumbai', 'bangalore', 'pune', 'noida', 'gurgaon']
            has_indian_snippet = any(x in best_snippet.lower() for x in indian_signals)
            has_indian_domain = any(x in domain for x in ['.in', '.co.in', '.org.in', '.net.in', '/in/'])
            is_indian = (
                ".in" in domain
                or has_indian_snippet
                or has_indian_domain
                or await is_indian_html(best_url, self.session)
            )

            tavily_result = {
                "website": best_url,
                "instagram": None,
                "linkedin": None,
                "confidence": 0.95 if domain.endswith('.in') or domain.endswith('.co.in') else 0.9,
                "is_sublabel": False,
                "reasoning": "Tavily strong match ranked by domain and content" if is_indian else "Weak match, fallback"
            }

        if not tavily_result:
            for url, snippet in valid_urls:
                skip = False
                domain = url.lower()
                has_indian_snippet = any(x in snippet.lower() for x in indian_signals)
                has_indian_domain = any(x in domain for x in ['.in', '.co.in', '.org.in', '.net.in', '/in/'])

                if ".com" in domain and any(term in domain for term in ['software', 'cloud', 'solutions', 'ai', 'consulting']):
                    if not await is_indian_html(url, self.session):
                        logger.warning(f"⚠️ Skipping suspicious .com fallback: {url}")
                        skip = True

                if not skip and (".in" in domain or has_indian_snippet or has_indian_domain or await is_indian_html(url, self.session)):
                    logger.info(f"✅ Using .com fallback with Indian signal: {url}")
                    tavily_result = {
                        "website": url,
                        "instagram": None,
                        "linkedin": None,
                        "confidence": 0.9,
                        "is_sublabel": False,
                        "reasoning": "Tavily fallback (non-.in with Indian signals)"
                    }
                    break
                else:
                    logger.info(f"⛔ Skipped fallback: {url}")

        openai_result = await self.analyze_with_openai(brand_name, all_results)

        if tavily_result and tavily_result["confidence"] >= openai_result["confidence"]:
            return tavily_result
        else:
            return openai_result


    async def verify_brands_from_csv(self, csv_path: str, start: int = 0, end: int = 1000) -> List[Dict]:
        try:
            df = pd.read_csv(csv_path)
            rows = df.iloc[start:end].to_dict(orient='records')
            results = []

            for i, row in enumerate(rows, 1):
                brand = row['Brand']
                self.current_subcategory = row.get("Subcategory", "")
                logger.info(f"🔍 Verifying {i}/{len(rows)}: {brand} - {self.current_subcategory}")
                result = await self.verify_brand(brand)

                results.append({
                    "Category": row.get("Category", ""),
                    "Subcategory": row.get("Subcategory", ""),
                    "Brand": brand,
                    "Count": row.get("Count", ""),
                    "Website": result.get("website"),
                    "Instagram": result.get("instagram"),
                    "LinkedIn": result.get("linkedin"),
                    "confidence": result.get("confidence"),
                    "is_sublabel": result.get("is_sublabel"),
                    "reasoning": result.get("reasoning")
                })
                await asyncio.sleep(1)
            return results
        except Exception as e:
            logger.error(f"CSV error: {e}")
            return []


async def main():
    verifier = SimpleBrandVerifier(
        openai_api_key="",  # Replace with your key
        tavily_api_key=""  # Replace with your key
    )

    async with verifier:
        csv_path = r"C:\Users\DELL\Downloads\brand_extraction\myntra_brand_map - myntra_brand_map.csv.csv"
        results = await verifier.verify_brands_from_csv(csv_path, start=3000, end=3100)
        df_output = pd.DataFrame(results)
        output_file = f"verified_brand_results_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.csv"
        df_output.to_csv(output_file, index=False)
        print(f"\n✅ Saved to: {output_file}")
        print(df_output.head())


if __name__ == "__main__":
    asyncio.run(main())
