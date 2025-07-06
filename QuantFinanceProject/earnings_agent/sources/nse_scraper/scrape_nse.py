# earnings_agent/sources/nse_scraper/scrape_nse.py
# Ingestion script for fetching raw financial data from the NSE website API.
# Version: 1.0
# Description:
# This script is designed to fit into the project's multi-stage data pipeline.
# Its sole responsibility is to:
#   1. Identify expected financial filings for a given period based on the company universe.
#   2. Scrape the NSE's two-step API to fetch the raw JSON data for each filing.
#   3. Store the pristine, untouched JSON response in the `raw_sources` table.
#   4. Log the outcome of every attempt in the `ingestion_log` table for auditability.
#
# It mirrors the "Expectation-Driven" logic and robustness of `fetch_xbrl.py`.

import time
import requests
import logging
import json
import hashlib
from datetime import datetime, date
from dateutil.relativedelta import relativedelta
from requests.exceptions import RequestException
from zoneinfo import ZoneInfo

# Internal project imports for database and configuration
from earnings_agent.storage.database import (
    create_ingestion_jobs,
    get_jobs_by_status,
    log_ingestion_success,
    log_ingestion_failure
)
from earnings_agent.storage.models import IngestionJob
from earnings_agent.config.universe import COMPANIES
# --- Standard Logging Setup ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(module)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
)

# --- Configuration & Constants ---
BASE_URL = "https://www.nseindia.com"
UI_URL = BASE_URL + "/companies-listing/corporate-filings-financial-results"
LISTING_API_URL = BASE_URL + "/api/corporates-financial-results"
DETAILS_API_URL = BASE_URL + "/api/corporates-financial-results-data"

# Headers to mimic a browser, crucial for avoiding being blocked.
HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": UI_URL,
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "X-Requested-With": "XMLHttpRequest",
}

# Politeness and Robustness settings
SESSION_TIMEOUT_SECONDS = 30
API_MAX_RETRIES = 3
API_INITIAL_DELAY_SECONDS = 5 # Initial delay for retries, will be increased exponentially.
POLITE_PAUSE_PER_COMPANY_SECONDS = 2 # Pause between processing each company.
POLITE_PAUSE_PER_REQUEST_SECONDS = 3 # Pause between individual API calls.

# As requested, the source type for data from this script.
SOURCE_TYPE = "NSE_SCRAPER"
INGESTION_SCRIPT_VERSION = "nse-api-ingestor-v1.0"

# --- Helper Functions (mirrored from fetch_xbrl.py for consistency) ---

def get_indian_fiscal_period(report_end_date: date) -> tuple[int, int]:
    """Calculates the Indian financial year and quarter from a report's end date."""
    month = report_end_date.month
    year = report_end_date.year
    fiscal_year = year if month >= 4 else year - 1
    if month in (4, 5, 6): return fiscal_year, 1
    if month in (7, 8, 9): return fiscal_year, 2
    if month in (10, 11, 12): return fiscal_year, 3
    else: return fiscal_year, 4





def seed_session() -> requests.Session:
    """Warms up a requests session to get necessary cookies from the NSE website."""
    sess = requests.Session()
    sess.headers.update(HEADERS)
    try:
        logging.info("Seeding new session by visiting the UI page...")
        resp = sess.get(UI_URL, timeout=SESSION_TIMEOUT_SECONDS)
        resp.raise_for_status()
        time.sleep(POLITE_PAUSE_PER_REQUEST_SECONDS) # Wait after seeding
        logging.info("Session seeded successfully.")
        return sess
    except RequestException as e:
        logging.error(f"Fatal error: Failed to seed session: {e}")
        raise


def fetch_json_with_retry(session: requests.Session, url: str, params: dict) -> dict | None:
    """
    Attempts to fetch JSON data from a URL with multiple retries and exponential backoff.
    This is a critical function for handling intermittent network issues with the NSE server.
    """
    for attempt in range(API_MAX_RETRIES):
        try:
            # Add a polite pause before every single request to the details API.
            time.sleep(POLITE_PAUSE_PER_REQUEST_SECONDS)
            
            resp = session.get(url, params=params, timeout=30)
            logging.info(f"Requesting URL: {resp.url}") # Log the exact URL for debugging
            resp.raise_for_status()
            return resp.json()

        except (RequestException, json.JSONDecodeError) as e:
            logging.warning(f"Attempt {attempt + 1}/{API_MAX_RETRIES} failed for URL {url}: {e}")
            if attempt + 1 == API_MAX_RETRIES:
                logging.error(f"All {API_MAX_RETRIES} attempts failed for URL {url}.")
                return None # Return None after all retries are exhausted.
            
            delay = API_INITIAL_DELAY_SECONDS * (2 ** attempt)
            logging.info(f"Waiting for {delay} seconds before retrying...")
            time.sleep(delay)
    return None

# --- Main Ingestion Logic ---

# In the new ingestion_task.py

# --- NEW: Helper function to calculate hash of JSON content ---
def get_json_hash(data: dict) -> str:
    """Calculates the SHA-256 hash of a JSON object."""
    # Dump to a compact string and encode to bytes for hashing
    encoded_data = json.dumps(data, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded_data).hexdigest()

def ingest_all_nse_api(start_date_str: str, to_date_str: str):
    """
    Main orchestration function, refactored to use the new architecture.
    """
    logging.info(f">>> Starting MONOLITHIC NSE API ingestion v{INGESTION_SCRIPT_VERSION} <<<")
    
    start_date = datetime.strptime(start_date_str, "%d-%m-%Y").date()
    end_date = datetime.strptime(to_date_str, "%d-%m-%Y").date()

    # Step 1: Create jobs for both Consolidated and Standalone types
    jobs_to_create: List[Dict] = []
    consolidation_types = ["Consolidated", "Standalone"]
    for company in COMPANIES:
        for conso_type in consolidation_types:
            # This simplified loop creates jobs for the entire date range's quarters
            current_fy, current_q = get_indian_fiscal_period(start_date)
            while True:
                q_end_month, q_end_year = ((6, current_fy), (9, current_fy), (12, current_fy), (3, current_fy + 1))[current_q-1]
                q_end_date = date(q_end_year if q_end_month < 12 else q_end_year + 1, q_end_month % 12 + 1, 1) - relativedelta(days=1)
                if q_end_date > end_date: break
                if q_end_date >= start_date:
                    jobs_to_create.append({
                        "ticker": company["ticker"], "fiscal_year": current_fy, "quarter": current_q,
                        "source_type": SOURCE_TYPE, "consolidation_status": conso_type,
                        "ingestion_script_version": INGESTION_SCRIPT_VERSION
                    })
                current_fy, current_q = (current_fy + 1, 1) if current_q == 4 else (current_fy, current_q + 1)

    if jobs_to_create:
        create_ingestion_jobs(jobs_data=jobs_to_create)
        logging.info(f"Created/verified {len(jobs_to_create)} jobs in the database.")

    # Step 2: Get all re-triable jobs
    jobs_to_process = get_jobs_by_status(['PENDING', 'MISSING_AT_SOURCE', 'FETCH_FAILED'])
    if not jobs_to_process:
        logging.info("No re-triable jobs to process. Exiting.")
        return
        
    # Step 3: Fetch the master list just once
    try:
        http_session = seed_session()
        master_list_params = {"index": "equities", "from_date": start_date_str, "to_date": to_date_str, "period": "Quarterly"}
# In scrape_nse.py
        response_data = http_session.get(LISTING_API_URL, params=master_list_params, timeout=45).json()
        all_announcements = response_data.get('data', []) if isinstance(response_data, dict) else response_data
        logging.info(f"Fetched {len(all_announcements)} total announcements from NSE master list.")
    except Exception as e:
        logging.critical(f"Could not fetch master list. Aborting. Error: {e}")
        for job in jobs_to_process:
            log_ingestion_failure(job.job_id, 'FETCH_FAILED', 'Could not fetch master announcement list.')
        return

    # Step 4: Build a precise lookup map
    announcements_map = {}
    for ann in all_announcements:
        if isinstance(ann, dict) and "symbol" in ann and "toDate" in ann:
            try:
                key_date = datetime.strptime(ann["toDate"], "%d-%b-%Y").date()
                key_symbol = ann["symbol"]
                status_val = ann.get('consolidated', '')
                key_status = "Unknown"
                if status_val == 'Consolidated': key_status = 'Consolidated'
                elif status_val == 'Non-Consolidated': key_status = 'Standalone'
                if key_status != "Unknown": announcements_map[(key_symbol, key_date, key_status)] = ann
            except (ValueError, TypeError): continue

    # Step 5: Loop through jobs and process them
    for job in jobs_to_process:
        fy, q, ticker, conso_status = job.fiscal_year, job.quarter, job.ticker, job.consolidation_status
        logging.info(f"--- Processing Job ID {job.job_id} for {ticker} {conso_status} Q{q} FY{fy} ---")
        
        q_end_month, q_end_year = ((6, fy), (9, fy), (12, fy), (3, fy + 1))[q-1]
        fiscal_date = date(q_end_year if q_end_month < 12 else q_end_year + 1, q_end_month % 12 + 1, 1) - relativedelta(days=1)
        
        found_announcement = announcements_map.get((ticker, fiscal_date, conso_status))
        
        if found_announcement:
            # --- THIS IS YOUR PRESERVED, UNTOUCHED CORE FETCHING LOGIC ---
            seq_id = found_announcement.get("seqNumber")
            from_date_api = found_announcement.get("fromDate", "").replace("-","")
            to_date_api = found_announcement.get("toDate", "").replace("-","")
            qtr_api = found_announcement.get("relatingTo", "").replace(" Quarter","").replace("First","Q1").replace("Second","Q2").replace("Third","Q3").replace("Fourth","Q4")
            audited_flag = "A" if found_announcement.get("audited") == "Audited" else "U"
            cumulative_flag = "C" if "Non-cumulative" not in found_announcement.get("cumulative", "") else "N"
            consolidated_flag = "C" if "Non-Consolidated" not in found_announcement.get("consolidated", "") else "N"
            ind_as_flag = "N" if "Ind-AS New" in found_announcement.get("indAs", "") else "O"
            params_string = f"{from_date_api}{to_date_api}{qtr_api}{audited_flag}{cumulative_flag}{consolidated_flag}{ind_as_flag}{ticker}"
            
            details_params = {"index": "equities", "seq_id": seq_id, "params": params_string}
            # -----------------------------------------------------------------

            raw_json_content = fetch_json_with_retry(http_session, DETAILS_API_URL, details_params)

            if raw_json_content:
                json_hash = get_json_hash(raw_json_content)
                filing_date_str = raw_json_content.get('filingDate') or raw_json_content.get('broadCastDate')
                filing_date_dt = datetime.strptime(filing_date_str, "%d-%b-%Y %H:%M") if filing_date_str else None

                log_ingestion_success(
                    job_id=job.job_id,
                    raw_data_hash=json_hash,
                    source_type=SOURCE_TYPE,
                    data_content=raw_json_content,
                    source_last_modified=filing_date_dt
                )
                logging.info(f"SUCCESS: Stored raw JSON for Job ID {job.job_id}")
# In scrape_nse.py
            else:
                log_ingestion_failure(job.job_id, 'FETCH_FAILED', 'Could not retrieve details JSON from API.')
        else:
            log_ingestion_failure(job.job_id, 'MISSING_AT_SOURCE', f'Filing for {conso_status} not found in master list.')

        time.sleep(POLITE_PAUSE_PER_COMPANY_SECONDS)

    logging.info(">>> MONOLITHIC NSE API ingestion process finished. <<<")

# In the new ingestion_task.py
if __name__ == "__main__":
    SEARCH_START_DATE = "01-04-2024"
    SEARCH_END_DATE = "30-06-2025" # Can be adjusted for backfills
    
    ingest_all_nse_api(start_date_str=SEARCH_START_DATE, to_date_str=SEARCH_END_DATE)