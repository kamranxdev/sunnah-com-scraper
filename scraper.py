import requests
from bs4 import BeautifulSoup
import json
import time
import os
import re
import argparse
import sys
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib3.util.retry import Retry
from requests.adapters import HTTPAdapter
from datetime import datetime
import traceback
import shutil
from typing import Any, List, Optional, Dict

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler("scraper.log"),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)

class ScraperState:
    """Manages persistence and resume capability."""
    STATE_FILE = "scraper_state.json"

    def __init__(self):
        self.completed_books = set() # Format: "slug:book_num"
        self.collection_langs = {}
        self.load()

    def load(self):
        if os.path.exists(self.STATE_FILE):
            try:
                with open(self.STATE_FILE, 'r') as f:
                    data = json.load(f)
                    self.completed_books = set(data.get('completed_books', []))
                    self.collection_langs = data.get('collection_langs', {})
            except Exception as e:
                logger.error(f"Failed to load state: {e}")

    def save(self):
        try:
            with open(self.STATE_FILE, 'w', encoding='utf-8') as f:
                json.dump({
                    'completed_books': list(self.completed_books),
                    'collection_langs': self.collection_langs,
                    'last_update': datetime.now().isoformat()
                }, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f"Failed to save state: {e}")

    def is_book_done(self, slug, book_num):
        return f"{slug}:{book_num}" in self.completed_books

    def mark_book_done(self, slug, book_num):
        self.completed_books.add(f"{slug}:{book_num}")
        self.save()

class NetworkManager:
    """Handles robust HTTP requests with retries and backoff."""
    def __init__(self):
        self.session = requests.Session()
        retries = Retry(
            total=5,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"]
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retries))
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'X-Requested-With': 'XMLHttpRequest'
        })

    def get(self, url, is_json=False):
        try:
            response = self.session.get(url, timeout=15)
            response.raise_for_status()
            return response.json() if is_json else response.content
        except Exception as e:
            logger.error(f"Request failed for {url}: {e}")
            traceback.print_exc()
            return None

class SunnahScraper:
    BASE_URL = "https://sunnah.com"
    AJAX_BASE = "https://sunnah.com/ajax"

    def __init__(self, output_dir="data", max_workers=5):
        self.output_dir = output_dir
        self.max_workers = max_workers
        self.net = NetworkManager()
        self.state = ScraperState()
        
        # Dedicated session for AJAX to avoid long retry waits on non-critical data
        self.ajax_session = requests.Session()
        self.ajax_session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'X-Requested-With': 'XMLHttpRequest'
        })
        
        if not os.path.exists(output_dir):
            os.makedirs(output_dir)

    @staticmethod
    def sanitize_filename(name):
        """Sanitizes a string to be used as a filename."""
        if not name:
            return "unknown"
        # Remove non-alphanumeric characters, except spaces, then replace spaces with underscores
        name = re.sub(r'[^\w\s-]', '', name).strip()
        name = re.sub(r'[-\s]+', '_', name)
        return name.lower()

    def get_soup(self, url):
        content = self.net.get(url)
        return BeautifulSoup(content, 'html.parser') if content else None

    def discover_collections(self):
        """Discovers all collections from the homepage."""
        logger.info("Discovering collections...")
        soup = self.get_soup(self.BASE_URL)
        if not soup: return []

        collections = []
        # Main collections
        for link in soup.select('.collection_title a'):
            href = link.get('href', '')
            if href and href.startswith('/') and len(href) > 1:
                slug = href.strip('/')
                collections.append({
                    "name": str(link.get_text(strip=True)),
                    "slug": slug,
                    "url": self.BASE_URL + href
                })
        
        # Additional collections in 'other_collection'
        for link in soup.select('.other_collection a'):
            href = link.get('href', '')
            if href and href.startswith('/') and len(href) > 1:
                slug = href.strip('/')
                if slug in ['about', 'news', 'developers', 'contact', 'support', 'quran']: continue
                collections.append({
                    "name": str(link.get_text(strip=True)),
                    "slug": slug,
                    "url": self.BASE_URL + href
                })
        
        # Deduplicate
        seen = set()
        unique_collections = []
        for c in collections:
            if c['slug'] not in seen:
                unique_collections.append(c)
                seen.add(c['slug'])
        return unique_collections

    def get_collection_langs(self, slug):
        """Fetches available languages for a collection, utilizing state cache."""
        if slug in self.state.collection_langs:
            return self.state.collection_langs[slug]

        logger.info(f"Checking supported languages for {slug}...")
        url = f"{self.BASE_URL}/{slug}"
        soup = self.get_soup(url)
        langs = ["english", "arabic"]
        
        if soup:
            scripts = soup.find_all('script')
            for script in scripts:
                if script.string and 'avbl_languages' in script.string:
                    match = re.search(r'var avbl_languages = \[(.*?)\];', script.string)
                    if match:
                        found_langs = match.group(1).replace('"', '').replace("'", "").replace(' ', '').split(',')
                        langs.extend([l for l in found_langs if l])
                    break
        
        self.state.collection_langs[slug] = list(dict.fromkeys(langs))
        self.state.save()
        return self.state.collection_langs[slug]

    def get_books(self, slug):
        """Retrieves all book links for a collection with bilingual titles."""
        url = f"{self.BASE_URL}/{slug}"
        soup = self.get_soup(url)
        if not soup: return []

        books = []
        for div in soup.select('.book_title, .book_info'):
            a = div.find('a')
            if not a: continue
            href = a.get('href', '')
            if href:
                parts = href.strip('/').split('/')
                if len(parts) >= 2:
                    # Bilingual title extraction
                    en_title = ""
                    ar_title = ""
                    
                    en_node = a.select_one('.english_book_name')
                    ar_node = a.select_one('.arabic_book_name')
                    
                    if en_node: en_title = en_node.get_text(strip=True)
                    if ar_node: ar_title = ar_node.get_text(strip=True)
                    
                    # Fallback for older/simpler collections
                    if not en_title and not ar_node:
                        full_text = a.get_text(strip=True)
                        # Attempt to split by common dividers or regex if needed, 
                        # but usually Sunnah.com uses these classes.
                        en_title = full_text
                    
                    books.append({
                        "number": str(parts[-1]),
                        "title": {
                            "english": str(en_title),
                            "arabic": str(ar_title)
                        },
                        "url": self.BASE_URL + href
                    })
        return books

    def fetch_translation(self, lang, slug, num):
        """AJAX worker for parallel fetching with silence on failure."""
        url = f"{self.AJAX_BASE}/{lang}/{slug}/{num}"
        try:
            response = self.ajax_session.get(url, timeout=5)
            if response.status_code == 200:
                data = response.json()
                if data and isinstance(data, list) and len(data) > 0:
                    return lang, data[0].get('hadithText', '')
        except Exception:
            pass 
        return lang, None

    def scrape_book(self, slug, book, langs=None, force=False):
        """Scrapes a single book with all requested metadata and translations."""
        if not force and self.state.is_book_done(slug, book['number']):
            logger.info(f"  Skipping {slug} book {book['number']} (already done)")
            return True

        logger.info(f"  Scraping {slug} book {book['number']}: {book['title']}...")
        soup = self.get_soup(book['url'])
        if not soup: return False

        if not langs:
            langs = self.get_collection_langs(slug)

        hadiths = []
        containers = soup.select('.actualHadithContainer')
        
        for container in containers:
            try:
                hadith_item = {
                    "hadith_id": str(container.get('id', 'unknown')),
                    "translations": {},
                    "grading": [],
                    "references": {}
                }
                hadith_item: dict[str, Any] = hadith_item # Type hint for Pyre

                # Core content
                translations: dict[str, str] = {}
                en_node = container.select_one('.english_hadith_full .text_details') or container.select_one('.english_hadith_full')
                if en_node: translations['english'] = str(en_node.get_text(strip=True))
                
                ar_node = container.select_one('.arabic_hadith_full')
                if ar_node: translations['arabic'] = str(ar_node.get_text(strip=True))
                
                hadith_item['translations'] = translations

                # Grading
                for grade_row in container.select('.hadith_grade tr'):
                    cols = grade_row.find_all('td')
                    if len(cols) >= 2:
                        hadith_item['grading'].append({
                            "grade": str(cols[0].get_text(strip=True)),
                            "by": str(cols[1].get_text(strip=True))
                        })

                # References & seq_num
                seq_num = None
                ref_table = container.select_one('.hadith_reference')
                if ref_table:
                    refs: dict[str, str] = {}
                    for row in ref_table.find_all('tr'):
                        cols = row.find_all('td')
                        if len(cols) == 2:
                            key = str(cols[0].get_text(strip=True).strip(':'))
                            val = str(cols[1].get_text(strip=True).strip())
                            refs[key] = val
                            if key == "Reference" or "Hadith" in val:
                                m = re.search(r'(\d+)$', val)
                                if m: seq_num = m.group(1)
                    hadith_item['references'] = refs
                
                if not seq_num:
                    hid = str(hadith_item['hadith_id'])
                    m = re.search(r'h(\d+)', hid)
                    if m: seq_num = m.group(1)

                # Fetch extra translations
                if seq_num and any(l not in ['english', 'arabic'] for l in langs):
                    with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
                        futures = {executor.submit(self.fetch_translation, l, slug, seq_num): l for l in langs if l not in ['english', 'arabic']}
                        for future in as_completed(futures):
                            l_key, l_text = future.result()
                            if l_text: hadith_item['translations'][l_key] = l_text

                hadiths.append(hadith_item)
            except Exception as e:
                logger.error(f"Error in {slug} book {book['number']} hadith {container.get('id')}: {e}")
                continue

        # Hierarchical Persistence
        collection_dir = os.path.join(self.output_dir, "collections", slug)
        books_dir = os.path.join(collection_dir, "books")
        os.makedirs(books_dir, exist_ok=True)

        sanitized_title = self.sanitize_filename(book.get('title', {}).get('english', ''))
        filename = f"{book['number']}_{sanitized_title}.json"
        try:
            with open(os.path.join(books_dir, filename), 'w', encoding='utf-8') as f:
                json.dump({
                    "collection": slug,
                    "book": book,
                    "metadata": {"timestamp": datetime.now().isoformat(), "languages": langs},
                    "hadiths": hadiths
                }, f, ensure_ascii=False, indent=2)
            self.state.mark_book_done(slug, book['number'])
            return True
        except Exception as e:
            logger.error(f"Failed to save {filename}: {e}")
            return False

    def get_collection_details(self, slug):
        """Fetches brief and detailed descriptions for a collection."""
        details = {
            "description": "",
            "about": ""
        }
        
        # 1. Get brief description from main collection page
        url = f"{self.BASE_URL}/{slug}"
        soup = self.get_soup(url)
        if soup:
            # Try multiple known selectors for the description
            col_info = soup.select_one('.collection_info') or soup.select_one('.col_intro') or soup.select_one('.col_info')
            if col_info:
                # Remove the "More information ..." link text if it exists
                for tag in col_info.select('a, .readmore'):
                    if 'More information' in tag.get_text():
                        tag.decompose()
                details["description"] = col_info.get_text(strip=True)

        # 2. Get detailed 'About' information
        about_url = f"{url}/about"
        about_soup = self.get_soup(about_url)
        if about_soup:
            # Try multiple known selectors for the about content
            about_text = about_soup.select_one('.about') or about_soup.select_one('.about_collection') or about_soup.select_one('.about_text')
            if about_text:
                details["about"] = about_text.get_text(strip=True)
            elif not details["about"]:
                # Fallback: sometimes the content might be directly in a generic container
                # if .about_text is missing but we're on the /about page.
                # However, from browser research, .about_text is the standard.
                pass

        return details

    def save_collection_metadata(self, col):
        """Saves high-level metadata for a collection, including details."""
        collection_dir = os.path.join(self.output_dir, "collections", col['slug'])
        os.makedirs(collection_dir, exist_ok=True)
        
        langs = self.get_collection_langs(col['slug'])
        books = self.get_books(col['slug'])
        details = self.get_collection_details(col['slug'])
        
        metadata = {
            "name": col['name'],
            "slug": col['slug'],
            "url": col['url'],
            "description": details["description"],
            "about": details["about"],
            "supported_languages": langs,
            "book_count": len(books),
            "last_updated": datetime.now().isoformat()
        }
        
        with open(os.path.join(collection_dir, "metadata.json"), 'w', encoding='utf-8') as f:
            json.dump(metadata, f, ensure_ascii=False, indent=2)

    def run_scrape(self, selected_slugs=None, lang_filter=None, book_filter=None, book_limit=None):
        """
        Generic scrape runner.
        selected_slugs: list of collection slugs
        lang_filter: list of languages
        book_filter: list of book numbers (strings)
        book_limit: int, limit number of books per collection
        """
        collections = self.discover_collections()
        if selected_slugs:
            collections = [c for c in collections if c['slug'] in selected_slugs]

        for col in collections:
            logger.info(f"Collection: {col['name']} ({col['slug']})")
            self.save_collection_metadata(col)
            
            avail_langs = self.get_collection_langs(col['slug'])
            target_langs = lang_filter if lang_filter else avail_langs
            
            books_list: List[Dict[str, Any]] = self.get_books(col['slug'])
            
            # Apply book filter if provided
            if book_filter:
                final_books = [b for b in books_list if b.get('number') in book_filter]
            elif book_limit is not None:
                final_books = books_list[:int(book_limit)]
            else:
                final_books = books_list
            
            if not final_books:
                logger.warning(f"No books found for criteria in {col['slug']}")
                continue

            for book in final_books:
                self.scrape_book(col['slug'], book, target_langs)
                time.sleep(1)


    def main_menu(self):
        while True:
            os.system('clear')
            print("==============================================")
            print("         Sunnah.com Scraper")
            print("==============================================")
            print("1. Full Scrape (Start or Continue)")
            print("2. Targeted Scrape (Specific Collection/Book)")
            print("3. Reset Scraper State (Clear Progress)")
            print("4. Exit")
            print("----------------------------------------------")
            choice = input("Option: ").strip()

            if choice == '1':
                # Automatically detects state and continues or starts fresh
                has_state = os.path.exists(ScraperState.STATE_FILE)
                msg = "Resuming last scrape..." if has_state else "Starting full scrape..."
                print(f"\n{msg}")
                self.run_scrape()
                input("\nFinished. Press Enter...")

            elif choice == '2':
                cols = self.discover_collections()
                print("\nAvailable Collections:")
                for i, c in enumerate(cols):
                    print(f"{i+1:2}. {c['name']} ({c['slug']})")
                
                try:
                    c_idx_str = input("\nSelect Collection Index: ").strip()
                    if not c_idx_str: continue
                    c_idx = int(c_idx_str) - 1
                    col = cols[c_idx]
                    
                    print(f"\n--- {col['name']} ---")
                    print("A. Scrape Full Collection")
                    print("B. Scrape Specific Book")
                    sub_choice = input("Option [A/B]: ").strip().upper()

                    if sub_choice == 'A':
                        self.run_scrape(selected_slugs=[col['slug']])
                    elif sub_choice == 'B':
                        books = self.get_books(col['slug'])
                        print("\nAvailable Books:")
                        for b in books:
                            b_num = b.get('number', '??')
                            b_title_dict = b.get('title', {})
                            b_title_en = b_title_dict.get('english', 'Unknown Book') if isinstance(b_title_dict, dict) else 'Unknown Book'
                            print(f"{b_num:>3}. {b_title_en}")
                        
                        b_num_input = input("\nEnter Book Number: ").strip()
                        if any(b.get('number') == b_num_input for b in books):
                            self.run_scrape(selected_slugs=[col['slug']], book_filter=[b_num_input])
                        else:
                            print("Invalid book number.")
                    else:
                        print("Invalid option.")
                except Exception as e:
                    print(f"Error: {e}")
                input("\nFinished. Press Enter...")

            elif choice == '3':
                confirm = input("Are you sure you want to reset state and logs? [y/N]: ")
                if confirm.lower() == 'y':
                    # Reset state
                    if os.path.exists(ScraperState.STATE_FILE):
                        os.remove(ScraperState.STATE_FILE)
                        self.state = ScraperState()
                    
                    # Reset log
                    if os.path.exists("scraper.log"):
                        with open("scraper.log", "w"): pass # Truncate file
                    
                    # Optional full clean
                    clear_data = input("Also clear all scraped data in the 'data' folder? [y/N]: ")
                    if clear_data.lower() == 'y':
                        if os.path.exists(self.output_dir):
                            shutil.rmtree(self.output_dir)
                            os.makedirs(self.output_dir)
                            print("Data folder has been cleared.")

                    print("\nReset complete. Progress and logs have been cleared.")
                input("\nPress Enter...")

            elif choice == '4':
                sys.exit()

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sunnah.com Senior Scraper")
    parser.add_argument("--menu", action="store_true")
    parser.add_argument("--slug", type=str)
    parser.add_argument("--langs", type=str)
    parser.add_argument("--books", type=int)
    parser.add_argument("--workers", type=int, default=5)
    
    args = parser.parse_args()
    scraper = SunnahScraper(max_workers=args.workers)

    if args.menu or len(sys.argv) == 1:
        scraper.main_menu()
    else:
        l_filter = args.langs.split(',') if args.langs else None
        scraper.run_scrape([args.slug] if args.slug else None, l_filter, book_limit=args.books)
