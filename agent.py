from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
import json
import os
import random
import re
import time
import xml.etree.ElementTree as ET
import requests
from google import genai
from google.genai import types

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
STATE_FILE = "seen_urls.json"

# Ambang batas skor QC minimal untuk dikirim ke Telegram (7 = bagus & realistis, 8+ = ideal)
MIN_QC_SCORE = 7
# Maksimal umur postingan (hari) — kini berlaku konsisten di semua scout
MAX_POST_AGE_DAYS = 14
# Minimal bounty/reward uang riil (USD/EUR/stablecoin) — sinkron antara regex & QC prompt
MIN_BOUNTY_USD = 25
# Maksimal kandidat yang dievaluasi AI per run
MAX_EVAL_PER_RUN = 12
# Maksimal riwayat URL yang disimpan (FIFO, urutan lama dibuang lebih dulu)
MAX_SEEN_URLS = 1500

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html;q=0.9,*/*;q=0.8",
}

# Menangkap nama jabatan MAUPUN stack teknis & kebutuhan proyek freelance/part-time berbayar
INFRA_ROLE_REGEX = re.compile(
    r"\b("
    r"devops|sre|site reliability|platform engineer|infrastructure|infra|"
    r"kubernetes|k8s|openshift|eks|gke|aks|helm|argocd|gitops|"
    r"cloud engineer|cloud architect|cloud migration|cloud security|"
    r"systems engineer|sysadmin|linux|ubuntu|rhel|bash|shell script|"
    r"terraform|ansible|iac|pulumi|cloudformation|"
    r"docker|container|ci/cd|github actions|gitlab ci|jenkins|"
    r"aws|azure|gcp|google cloud|vmware|vsphere|mlops|ai infra|"
    r"prometheus|grafana|observability|"
    r"backend|python|fastapi|django|flask|node\.?js|golang|api integration|"
    r"automation|scraper|scraping|etl|data pipeline|data engineer|sql|postgres|postgresql"
    r")\b",
    re.IGNORECASE,
)

# Role non-target & link-farm (HANYA dicek di judul/header agar deskripsi DevOps tidak ikut terbuang)
EXCLUDE_TITLE_ROLES_REGEX = re.compile(
    r"(?:\b(?:business development|sales|account executive|marketing|recruiter|"
    r"product manager|frontend|react|mobile|ios|android|designer|ui/ux|"
    r"forward deployed|solutions engineer|customer engineer|field engineer)\b|"
    r"\b\d+\+\s+(?:devops|tech|remote)\s+jobs\b|"
    r"\bjobs\s+that\s+opened\b)",
    re.IGNORECASE,
)

# Dealbreaker kompensasi / tipe kerja (dicek di judul maupun pembuka deskripsi)
EXCLUDE_DEALBREAKER_REGEX = re.compile(
    r"\b(?:commission[\s-]?only|equity[\s-]?only|unpaid|volunteer|intern|internship|"
    r"rev[\s-]?share|revenue[\s-]?share|deferred\s+pay(?:ment)?)\b",
    re.IGNORECASE,
)

# Blacklist level jabatan struktural/korporat full-time di judul lowongan
FULLTIME_TITLE_REGEX = re.compile(
    r"\b(staff|principal|head\s+of|vp|vice\s+president|director|engineering\s+manager)\b",
    re.IGNORECASE,
)

# Blacklist job seeker, reward < $25 (tanpa salah membunuh $5,000 / $12k / $1.500 / range $15-$40), & honeypot
NOISE_LISTING_REGEX = re.compile(
    r"(?:"
    r"^\s*\[(?:seeking|for\s*hire)\]|"
    r"\bfor\s+hire\b|"
    r"\b\d{2}\s*[mf]\b.*\blooking\s+for\b|"
    r"\blooking\s+for\s+(?:a\s+|an\s+)?(?:remote|it|devops|cloud|sysadmin|full[\s-]?time|part[\s-]?time|entry[\s-]?level|junior|senior)?\s*(?:position|role|job|opportunity|work)\b|"
    r"\[\s*\$\s*(?:0|[1-9]|1\d|2[0-4])(?:\.\d{1,2})?\s*\]|"
    r"(?<!\w)\$\s*(?:0|[1-9]|1\d|2[0-4])(?:\.\d{1,2})?"
    r"(?![\d,kKmM]|\.\d{3}|\s*(?:[-–]|\bto\b)\s*\$?(?:2[5-9]|[3-9]\d|\d{3,}))"
    r"(?:\s*(?:site\s*credit|credit|bounty|budget|usd|eur)|(?:\s*/\s*|\s+per\s+)(?:hr|hour))\b|"
    r"\bsite\s*credit\b|"
    r"\bstore\s*credit\b|"
    r"\bswag\s*only\b|"
    r"bounty-plaza|"
    r"bountyscout|"
    r"automated\s+ci\s+conformance\s+mirror|"
    r"manual\s+pull\s+requests\s+from\s+human\s+engineers\s+are\s+not\s+reviewed|"
    r"settlement\s+rail:|"
    r"companion\s+quorum\s+suite|"
    r"\[deleted\]|"
    r"\[removed\]"
    r")",
    re.IGNORECASE,
)

# Pola indikasi work proxy / sub-contracting ilegal atas nama orang lain
PROXY_SCAM_REGEX = re.compile(
    r"(?:"
    r"\b(?:work\s+under\s+my\s+name|use\s+my\s+identity|take\s+interviews?\s+for\s+me|proxy\s+(?:work|job|interview|engineer))\b|"
    r"\b(?:split\s+(?:the\s+)?(?:salary|paycheck|income)|share\s+my\s+account)\b"
    r")",
    re.IGNORECASE,
)

# Nominal >= $25 (termasuk format ribuan koma seperti 1,000 / 12,500)
_BOUNTY_AMOUNT = r"(?:2[5-9]|[3-9]\d|[1-9]\d{2,}|[1-9]\d{0,2}(?:,\d{3})+)(?:\.\d{1,2})?"

# Bukti issue GitHub benar-benar memiliki hadiah uang riil >= $25 / stablecoin utama
BOUNTY_PROOF_REGEX = re.compile(
    rf"(?:"
    rf"(?:bounty|reward|prize|💎|💰)\s*(?:of|:|-|is|amount)?\s*(?:\$|€|usdt|usdc)\s*{_BOUNTY_AMOUNT}\b|"
    rf"(?:bounty|reward|prize|💎|💰)\s*(?:of|:|-|is|amount)?\s*{_BOUNTY_AMOUNT}\s*(?:usd|eur|usdt|usdc)\b|"
    rf"(?:\$|€)\s*{_BOUNTY_AMOUNT}\s*(?:usd|eur|bounty|reward|prize)\b|"
    rf"(?:[\[\(])\s*(?:\$|€)\s*{_BOUNTY_AMOUNT}\s*(?:[\]\)])|"
    rf"(?:algora\.io|opire\.dev|issuehunt\.io|polar\.sh)/[^\s]*bounty"
    rf")",
    re.IGNORECASE,
)

# Blacklist regional tertutup
GEO_EXCLUDE_REGEX = re.compile(
    r"(?:\[\s*(?:us|usa|u\.s\.|uk|eu|europe|canada|india|latam|americas)\s*\]|"
    r"\(\s*(?:us|usa|u\.s\.|uk|eu|europe|canada|india)\s*(?:only)?\s*\)|"
    r"remote\s*[-–(:]\s*(?:us|usa|u\.s\.|uk|eu|europe|canada|india|latam|americas)\s*[)\],]|"
    r"\b(?:us|usa|uk|eu|canada|india)\s+only\b|"
    r"\b(?:us|usa|uk|eu)\s+citizens?\b|"
    r"\bw2\s+only\b|"
    r"\bsecurity\s+clearance\b|"
    r"\b(?:must\s+(?:be\s+located|reside)\s+in|applicants?\s+(?:must\s+be\s+)?based\s+in)\s+(?:the\s+)?(?:us|usa|uk|eu|europe|canada)\b)",
    re.IGNORECASE,
)

# Blacklist komitmen berat / tabrakan jam kerja full-time
HEAVY_COMMITMENT_REGEX = re.compile(
    r"(?:\b(?:35|40)\s*(?:hrs?|hours?)\s*(?:/|per)\s*week\b|"
    r"\bfull[\s-]?time\s+(?:hours|availability|commitment|schedule)\b|"
    r"\b(?:must|required\s+to)\s+overlap\s+with\s+(?:us|est|pst|cst|mst|cet|uk)\b|"
    r"\b(?:us|est|pst|cet)\s+business\s+hours\b)",
    re.IGNORECASE,
)

# Prioritas tinggi untuk sinyal freelance / part-time / async (kata umum seperti "setup"/"audit" diperketat)
ASYNC_PRIORITY_REGEX = re.compile(
    r"\b("
    r"async|asynchronous|part[\s-]?time|fractional|advisory|project[\s-]?based|"
    r"retainer|bounty|flexible\s+hours|weekend|one[\s-]?off|quick\s+fix|"
    r"hourly|fixed[\s-]?price|fixed[\s-]?budget|milestone|"
    r"security\s+audit|infra(?:structure)?\s+audit|cloud\s+migration\s+project"
    r")\b",
    re.IGNORECASE,
)

# Sinyal eksplisit freelance/part-time untuk prioritas ranking di atas kontrak umum
FREELANCE_PARTTIME_REGEX = re.compile(
    r"\b(freelance(?:r)?|part[\s-]?time|fractional|retainer|side[\s-]?gig|project[\s-]?based|hourly|fixed[\s-]?price|bounty)\b",
    re.IGNORECASE,
)

# Blacklist proyek yang mewajibkan modal langganan AI atau API key pribadi (BYOK)
BYOK_EXCLUDE_REGEX = re.compile(
    r"(?:\b(?:own|your|personal|bring\s+your\s+own)\s+(?:api\s+keys?|api\s+credits?|openai\s+key|anthropic\s+key|subscription|account)\b|"
    r"\bbyok\b|"
    r"\b(?:claude\s+pro|chatgpt\s+plus|gpt[\s-]?4\s+subscription|cursor\s+pro|midjourney\s+subscription)\s+(?:required|needed|must\s+have)\b|"
    r"\bmust\s+(?:have|provide|use)\s+(?:your\s+own\s+)?(?:claude\s+pro|chatgpt\s+plus|paid\s+ai|api\s+credits?)\b|"
    r"\bself[\s-]?funded\s+(?:api|tokens?|compute)\b)",
    re.IGNORECASE,
)

# Blacklist talent marketplace / agensi perantara / iklan rekrutmen massal
AGENCY_EXCLUDE_REGEX = re.compile(
    r"(?:\b(?:lemon\.io|toptal|turing\.com|bairesdev|andela|proxify|gun\.io|x-team|crossover|arc\.dev|usebraintrust)\b|"
    r"utm_medium=job_ad)",
    re.IGNORECASE,
)

# Skill mapping profil teknis (Cloud, K8s, IaC, Automation/Backend, Data/AI Infra)
PROFILE_KEYWORDS = {
    "OpenShift / K8s": [
        "openshift",
        "kubernetes",
        "k8s",
        "gke",
        "eks",
        "aks",
        "helm",
        "podman",
        "docker",
        "container",
    ],
    "IaC & Automation": [
        "terraform",
        "ansible",
        "ci/cd",
        "github actions",
        "gitlab ci",
        "jenkins",
        "gitops",
        "argocd",
        "pulumi",
        "automation",
        "bash",
    ],
    "Cloud & Linux": [
        "aws",
        "azure",
        "gcp",
        "google cloud",
        "alibaba cloud",
        "rhel",
        "linux",
        "ubuntu",
        "nginx",
    ],
    "Backend & Data": [
        "python",
        "fastapi",
        "django",
        "flask",
        "golang",
        "node.js",
        "api integration",
        "etl",
        "data pipeline",
        "sql",
        "postgresql",
        "postgres",
        "scraping",
    ],
    "AI Infra & Observability": [
        "ai platform",
        "dataiku",
        "mlops",
        "gpu",
        "sre",
        "devops",
        "platform",
        "prometheus",
        "grafana",
        "security",
    ],
}

# Pola deteksi proyek lepas / kontrak / fractional / part-time / bayaran per jam atau proyek
CONTRACT_REGEX = re.compile(
    r"(?<!smart\s)(?<!federal\s)(?<!government\s)(?<!no\s)(?<!not\s)\b("
    r"contract(?:or)?|freelance(?:r)?|b2b|c2c|corp[\s-]to[\s-]corp|"
    r"hourly|retainer|part[\s-]?time|fractional|1099|project[\s-]based|"
    r"short[\s-]term|outside\s+ir35|independent\s+contractor|"
    r"bounty|milestone|one[\s-]?off|moonlight(?:ing)?|side[\s-]?gig|"
    r"fixed[\s-]?price|fixed[\s-]?budget|paid\s+(?:gig|project|task|work|opportunity)|"
    r"\d{1,2}\s*[-–to]+\s*(?:1[0-9]|2[0-5])\s*(?:hrs?|hours?)\s*(?:/|per)\s*week"
    r")\b",
    re.IGNORECASE,
)

NO_CONTRACT_REGEX = re.compile(
    r"\b(?:no|not\s+a)\s+(?:contract|contractors|freelance|freelancers|c2c|b2b)\b",
    re.IGNORECASE,
)

# Token kata kunci model non-teks yang dilewati saat auto-discovery Gemini
NON_TEXT_MODEL_KEYWORDS = (
    "embedding",
    "tts",
    "audio",
    "image",
    "live",
    "gemma",
    "aqa",
    "veo",
    "imagen",
    "learnlm",
    "robotics",
    "computer-use",
)


def parse_date_and_check_fresh(
    raw_val, max_age_days: int = MAX_POST_AGE_DAYS
) -> tuple[str, bool]:
    """Mem-parsing timestamp Unix, ISO 8601, atau RFC 2822 RSS dan memvalidasi umur postingan."""
    if raw_val is None or str(raw_val).strip() == "":
        return "", True

    dt = None
    try:
        if isinstance(raw_val, (int, float)) or re.fullmatch(
            r"\d{10,13}", str(raw_val).strip()
        ):
            ts = float(raw_val)
            if ts > 1e12:
                ts /= 1000.0
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        else:
            s = str(raw_val).strip()
            if re.match(r"^\d{4}-\d{2}-\d{2}", s):
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            else:
                dt = parsedate_to_datetime(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        return str(raw_val)[:10], True

    age_seconds = (datetime.now(timezone.utc) - dt).total_seconds()
    return dt.strftime("%Y-%m-%d"), age_seconds <= (max_age_days * 86400)


def load_seen_urls() -> list:
    """Memuat riwayat URL secara berurutan (FIFO) agar pemangkasan hanya membuang URL terlama."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return list(dict.fromkeys(str(u) for u in data if u))
        except Exception as e:
            print(f"[!] Gagal membaca {STATE_FILE}: {e}")
    return []


def save_seen_urls(seen_urls: list):
    ordered_unique = list(dict.fromkeys(seen_urls))[-MAX_SEEN_URLS:]
    with open(STATE_FILE, "w") as f:
        json.dump(ordered_unique, f, indent=2)


def _send_single_telegram_chunk(url: str, chat_id: str, text: str) -> bool:
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(url, json=payload, timeout=15)
        if resp.status_code != 200:
            print(f"[!] Gagal kirim HTML ({resp.text[:120]}), fallback teks biasa...")
            payload.pop("parse_mode")
            # Pertahankan URL di fallback teks biasa agar link apply tidak hilang
            plain = re.sub(
                r"<a\s+href=['\"]([^'\"]+)['\"]>([^<]+)</a>",
                lambda m: f"{html.unescape(m.group(2))} ({html.unescape(m.group(1))})",
                text,
            )
            payload["text"] = html.unescape(re.sub(r"<[^>]+>", "", plain))[:4000]
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code != 200:
                print(f"[!] Fallback teks biasa gagal: {resp.text[:120]}")
        return resp.status_code == 200
    except Exception as e:
        print(f"[!] Error Telegram API: {e}")
        return False


def send_telegram_messages(blocks: list[str], max_len: int = 3600) -> bool:
    """Mengirim daftar blok pesan HTML ke Telegram dengan chunking aman < 4096 karakter."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[!] TELEGRAM_BOT_TOKEN atau TELEGRAM_CHAT_ID belum diset.")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN.strip()}/sendMessage"
    chat_id = TELEGRAM_CHAT_ID.strip()

    chunks = []
    current = ""

    for block in blocks:
        if len(block) > max_len:
            if current.strip():
                chunks.append(current.strip())
                current = ""
            sub = ""
            for line in block.splitlines(keepends=True):
                if len(sub) + len(line) > max_len:
                    chunks.append(sub.strip())
                    sub = line
                else:
                    sub += line
            if sub.strip():
                chunks.append(sub.strip())
            continue

        if len(current) + len(block) > max_len:
            chunks.append(current.strip())
            current = block
        else:
            current += block

    if current.strip():
        chunks.append(current.strip())

    all_ok = True
    for idx, chunk in enumerate(chunks, 1):
        if not _send_single_telegram_chunk(url, chat_id, chunk):
            all_ok = False
        if idx < len(chunks):
            time.sleep(0.4)

    return all_ok


def extract_matched_skills(text: str) -> list:
    lower = text.lower()
    matched = []
    for category, kws in PROFILE_KEYWORDS.items():
        if any(re.search(r"\b" + re.escape(kw) + r"\b", lower) for kw in kws):
            matched.append(category)
    return matched


def is_valid_gig(
    header_or_title: str,
    full_text: str,
    is_freelance_board: bool = False,
    url: str = "",
) -> bool:
    combined_head = f"{header_or_title} {full_text[:1000]}"

    # Buang job seeker, reward < $25, site credit, deleted, proxy scam, & honeypot
    if (
        NOISE_LISTING_REGEX.search(url)
        or NOISE_LISTING_REGEX.search(header_or_title)
        or NOISE_LISTING_REGEX.search(full_text[:1000])
    ):
        return False

    if PROXY_SCAM_REGEX.search(combined_head) or PROXY_SCAM_REGEX.search(full_text):
        return False

    if (
        AGENCY_EXCLUDE_REGEX.search(url)
        or AGENCY_EXCLUDE_REGEX.search(combined_head)
        or AGENCY_EXCLUDE_REGEX.search(full_text)
    ):
        return False

    # Tolak jabatan korporat struktural jika tidak eksplisit async/part-time
    if FULLTIME_TITLE_REGEX.search(header_or_title) and not ASYNC_PRIORITY_REGEX.search(
        combined_head
    ):
        return False

    # Tolak full-time kecuali ada penegasan kontrak / freelance / part-time / async
    if re.search(
        r"\b(full[\s-]time|permanent\s+role|w2\s+employee)\b",
        combined_head,
        re.IGNORECASE,
    ):
        if not (
            ASYNC_PRIORITY_REGEX.search(combined_head)
            or CONTRACT_REGEX.search(combined_head)
        ):
            return False

    if HEAVY_COMMITMENT_REGEX.search(combined_head) or HEAVY_COMMITMENT_REGEX.search(
        full_text
    ):
        return False

    if GEO_EXCLUDE_REGEX.search(combined_head) or GEO_EXCLUDE_REGEX.search(full_text):
        return False

    if BYOK_EXCLUDE_REGEX.search(combined_head) or BYOK_EXCLUDE_REGEX.search(full_text):
        return False

    # Cek role non-target HANYA di judul/header, dealbreaker bayaran di judul + pembuka
    if EXCLUDE_TITLE_ROLES_REGEX.search(header_or_title):
        return False
    if EXCLUDE_DEALBREAKER_REGEX.search(combined_head):
        return False

    if not INFRA_ROLE_REGEX.search(f"{header_or_title} {full_text[:1500]}"):
        return False

    if not is_freelance_board:
        if NO_CONTRACT_REGEX.search(full_text):
            return False
        return bool(CONTRACT_REGEX.search(f"{header_or_title} {full_text}"))

    return True


def verify_reddit_post_alive(item_url: str, max_age_seconds: int) -> bool:
    """Memastikan postingan Reddit belum dihapus ([deleted]/[removed]), tidak di-banned, dan masih baru."""
    # Hindari request .json pada URL redirect non-Reddit (mis. fallback Google News RSS)
    if "reddit.com/r/" not in item_url.lower() or "/comments/" not in item_url.lower():
        return True

    try:
        clean_url = item_url.split("?")[0].rstrip("/")
        json_url = f"{clean_url}.json"
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; SideGigRadar/2.5; +https://github.com)",
            "Accept": "application/json",
        }
        resp = requests.get(json_url, headers=headers, timeout=10)
        if resp.status_code in (403, 404, 410, 451):
            return False
        if resp.status_code != 200:
            return True

        data = resp.json()
        if not isinstance(data, list) or not data:
            return False
        post_data = data[0]["data"]["children"][0]["data"]

        author = str(post_data.get("author") or "").strip().lower()
        selftext = str(post_data.get("selftext") or "").strip().lower()
        removed_cat = post_data.get("removed_by_category")
        created_utc = float(post_data.get("created_utc") or 0)

        if author in ("", "[deleted]", "[removed]", "automoderator"):
            return False
        if selftext in ("[deleted]", "[removed]"):
            return False
        if removed_cat:
            return False
        if created_utc and (time.time() - created_utc) > max_age_seconds:
            return False

        if len(data) > 1:
            comments = data[1].get("data", {}).get("children", [])
            for c in comments[:8]:
                c_body = str(c.get("data", {}).get("body") or "").lower()
                if any(
                    flag in c_body
                    for flag in ("proxy scam", "op was banned", "is a scam", "work proxy")
                ):
                    return False

        return True
    except Exception:
        return True


def fetch_reddit_hiring_gigs() -> list:
    """Scout 1: Postingan [Hiring] berbayar dari klien langsung di Reddit."""
    jobs = []
    subreddits = [
        "forhire",
        "freelance_forhire",
        "hiring",
        "devopsjobs",
        "techjobs",
        "sysadminjobs",
        "PythonJobs",
    ]
    seen_post_urls = set()
    max_age_seconds = MAX_POST_AGE_DAYS * 86400
    cutoff_ts = int(time.time() - max_age_seconds)

    mirror_headers = {
        "User-Agent": "SideGigRadar/2.5 (personal-job-scanner; non-commercial)",
        "Accept": "application/json",
    }

    def _process_post(
        sub: str,
        title: str,
        body: str,
        author: str,
        item_url: str,
        raw_date,
    ):
        if not item_url or item_url in seen_post_urls:
            return

        date_str, is_fresh = parse_date_and_check_fresh(raw_date)
        if not is_fresh:
            return
        if not author or author.strip().lower() in ("[deleted]", "[removed]", "automoderator"):
            return
        if not body or body.strip().lower() in ("[deleted]", "[removed]"):
            return
        if NOISE_LISTING_REGEX.search(title):
            return

        lower_t = title.lower()
        if not any(tag in lower_t for tag in ["[hiring]", "[task]", "hiring"]):
            return

        is_freelance_sub = sub.lower() in ["forhire", "freelance_forhire", "hiring"]
        if is_valid_gig(title, body, is_freelance_board=is_freelance_sub, url=item_url):
            matched = extract_matched_skills(f"{title} {body}")
            if matched:
                if not verify_reddit_post_alive(item_url, max_age_seconds):
                    return
                seen_post_urls.add(item_url)
                jobs.append({
                    "source": f"Reddit r/{sub}",
                    "title": title,
                    "company": f"u/{author}",
                    "url": item_url,
                    "date": date_str,
                    "matches": matched,
                    "description": body[:1500] or title,
                })

    for sub in subreddits:
        fetched = False
        errors = []

        # JALUR 1: Arctic Shift API
        try:
            as_url = (
                "https://arctic-shift.photon-reddit.com/api/posts/search"
                f"?subreddit={sub}&after={cutoff_ts}&limit=100&sort=desc"
            )
            resp = requests.get(as_url, headers=mirror_headers, timeout=15)
            resp.raise_for_status()
            for post in resp.json().get("data", []):
                title = html.unescape(str(post.get("title") or "")).strip()
                body = html.unescape(str(post.get("selftext") or "")).strip()
                author = str(post.get("author") or "").strip()
                permalink = str(post.get("permalink") or "").strip()
                post_id = str(post.get("id") or "").strip()
                item_url = (
                    f"https://www.reddit.com{permalink}"
                    if permalink.startswith("/")
                    else (
                        f"https://www.reddit.com/r/{sub}/comments/{post_id}/"
                        if post_id
                        else ""
                    )
                )
                created_ts = int(float(post.get("created_utc") or 0))
                _process_post(sub, title, body, author, item_url, created_ts)
            fetched = True
        except Exception as e:
            errors.append(f"ArcticShift: {e}")

        # JALUR 2: PullPush API
        if not fetched:
            try:
                pp_url = (
                    "https://api.pullpush.io/reddit/search/submission/"
                    f"?subreddit={sub}&after={cutoff_ts}&size=100"
                )
                resp = requests.get(pp_url, headers=mirror_headers, timeout=15)
                resp.raise_for_status()
                for post in resp.json().get("data", []):
                    title = html.unescape(str(post.get("title") or "")).strip()
                    body = html.unescape(str(post.get("selftext") or "")).strip()
                    author = str(post.get("author") or "").strip()
                    permalink = str(post.get("permalink") or "").strip()
                    post_id = str(post.get("id") or "").strip()
                    item_url = (
                        f"https://www.reddit.com{permalink}"
                        if permalink.startswith("/")
                        else (
                            f"https://www.reddit.com/r/{sub}/comments/{post_id}/"
                            if post_id
                            else ""
                        )
                    )
                    created_ts = int(float(post.get("created_utc") or 0))
                    _process_post(sub, title, body, author, item_url, created_ts)
                fetched = True
            except Exception as e:
                errors.append(f"PullPush: {e}")

        # JALUR 3: Google News RSS Indexer
        if not fetched:
            try:
                gnews_url = (
                    "https://news.google.com/rss/search"
                    f"?q=site:reddit.com/r/{sub}+%22hiring%22+when:7d&hl=en-US&gl=US&ceid=US:en"
                )
                resp = requests.get(gnews_url, headers=HEADERS, timeout=15)
                resp.raise_for_status()
                root = ET.fromstring(resp.text)

                for item in root.findall(".//item"):
                    raw_title = html.unescape(item.findtext("title") or "").strip()
                    title = re.sub(r"\s*-\s*Reddit$", "", raw_title).strip()
                    raw_desc = html.unescape(item.findtext("description") or "")
                    pub_date = item.findtext("pubDate") or ""
                    link_match = re.search(
                        r'href="(https://www\.reddit\.com/r/[^"]+)"', raw_desc
                    )
                    item_url = (
                        link_match.group(1)
                        if link_match
                        else (item.findtext("link") or "").strip()
                    )
                    body = re.sub(r"<[^>]+>", " ", raw_desc).strip()
                    _process_post(sub, title, body, "reddit_client", item_url, pub_date)
                fetched = True
            except Exception as e:
                errors.append(f"GNews: {e}")

        if not fetched:
            print(f"[-] Semua jalur Reddit (r/{sub}) gagal -> {' | '.join(errors)}")

        time.sleep(0.8)

    print(f"[*] Reddit [Hiring] valid: {len(jobs)} listing")
    return jobs


def fetch_himalayas_contracts() -> list:
    """Scout 2: Proyek Part-Time / Contractor / Freelance dari Himalayas API."""
    jobs = []
    try:
        url = "https://himalayas.app/jobs/api?limit=100"
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        res = resp.json()

        for item in res.get("jobs", []):
            date_str, is_fresh = parse_date_and_check_fresh(item.get("pubDate"))
            if not is_fresh:
                continue

            emp_type = str(item.get("employmentType") or "").lower()
            title = str(item.get("title") or "").strip()
            desc = re.sub(
                r"<[^>]+>",
                " ",
                str(item.get("description") or item.get("excerpt") or ""),
            )

            is_explicit_contract = any(
                k in emp_type for k in ["part", "contract", "freelance", "temp"]
            )
            if not is_explicit_contract and not CONTRACT_REGEX.search(f"{title} {desc}"):
                continue

            restrictions = item.get("locationRestrictions") or []
            if restrictions and not any(
                any(
                    ok in str(loc).lower()
                    for ok in ["worldwide", "anywhere", "asia", "apac", "indonesia"]
                )
                for loc in restrictions
            ):
                continue

            item_url = str(item.get("applicationLink") or item.get("guid") or "")
            header_meta = f"{title} | {emp_type}"

            if is_valid_gig(
                header_meta, desc, is_freelance_board=is_explicit_contract, url=item_url
            ):
                matched = extract_matched_skills(f"{title} {desc}")
                if matched:
                    jobs.append({
                        "source": f"Himalayas ({item.get('employmentType') or 'Contract'})",
                        "title": title,
                        "company": str(item.get("companyName") or "Client").strip(),
                        "url": item_url,
                        "date": date_str,
                        "matches": matched,
                        "description": desc[:1500],
                    })
    except Exception as e:
        print(f"[-] Himalayas error: {e}")

    print(f"[*] Himalayas kontrak/part-time valid: {len(jobs)} listing")
    return jobs


def fetch_hn_freelance_gigs() -> list:
    """Scout 3: Scan thread 'Seeking Freelancer' & proyek kontrak/part-time terbaru di Hacker News."""
    jobs = []
    try:
        url = "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=15"
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        hits = resp.json().get("hits", [])

        target_stories = []
        for h in hits:
            st = h.get("title", "").lower()
            if "freelancer" not in st and "hiring" not in st:
                continue
            # Thread bulanan tetap aktif ~35-45 hari; komentarnya tetap difilter MAX_POST_AGE_DAYS
            _, story_recent = parse_date_and_check_fresh(
                h.get("created_at"), max_age_days=45
            )
            if story_recent:
                target_stories.append(h)

        for story in target_stories[:4]:
            story_id = story["objectID"]
            story_title = story.get("title", "").lower()
            is_freelancer_thread = "freelancer" in story_title

            query_str = (
                "devops OR kubernetes OR terraform OR sre OR infrastructure OR aws OR"
                " azure OR cloud OR python OR automation OR backend OR linux"
            )
            comments_url = (
                "https://hn.algolia.com/api/v1/search_by_date"
                f"?tags=comment,story_{story_id}"
                f"&query={requests.utils.quote(query_str)}"
                f"&hitsPerPage=500"
            )
            c_resp = requests.get(comments_url, headers=HEADERS, timeout=15)
            c_resp.raise_for_status()

            for hit in c_resp.json().get("hits", []):
                if str(hit.get("parent_id")) != str(story_id):
                    continue

                date_str, is_fresh = parse_date_and_check_fresh(hit.get("created_at"))
                if not is_fresh:
                    continue

                raw_html = hit.get("comment_text", "")
                text = html.unescape(raw_html)
                text_with_newlines = re.sub(r"</?p>", "\n", text)
                clean_text = re.sub(r"<[^>]+>", " ", text_with_newlines).strip()
                upper = clean_text.upper()

                if "SEEKING WORK" in upper or "FOR HIRE" in upper:
                    continue

                lines = [
                    line.strip() for line in clean_text.splitlines() if line.strip()
                ]
                first_line = lines[0] if lines else clean_text[:160]

                if "ONSITE" in first_line.upper() and "REMOTE" not in first_line.upper():
                    continue

                item_url = f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
                if is_valid_gig(
                    first_line,
                    clean_text,
                    is_freelance_board=is_freelancer_thread,
                    url=item_url,
                ):
                    matched_skills = extract_matched_skills(clean_text)
                    if matched_skills:
                        snippet = clean_text[:140].replace("\n", " ") + "..."
                        tag_label = (
                            "HN Seeking Freelancer"
                            if is_freelancer_thread
                            else "HN Contract"
                        )
                        jobs.append({
                            "source": tag_label,
                            "title": snippet,
                            "company": hit.get("author", "HN Client"),
                            "url": item_url,
                            "date": date_str,
                            "matches": matched_skills,
                            "description": clean_text[:1500],
                        })
    except Exception as e:
        print(f"[-] HN error: {e}")

    print(f"[*] HN freelance/kontrak valid: {len(jobs)} listing")
    return jobs


def fetch_remotive_contracts() -> list:
    """Scout 4: Proyek kontrak/B2B/part-time DevOps, Software & Data dari Remotive."""
    jobs = []
    categories = ["devops", "software-dev", "data"]
    seen_ids = set()

    for cat in categories:
        try:
            url = f"https://remotive.com/api/remote-jobs?category={cat}&limit=100"
            resp = requests.get(url, headers=HEADERS, timeout=15)
            resp.raise_for_status()

            for item in resp.json().get("jobs", []):
                job_id = item.get("id")
                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)

                date_str, is_fresh = parse_date_and_check_fresh(
                    item.get("publication_date")
                )
                if not is_fresh:
                    continue

                job_type = str(item.get("job_type") or "").lower()
                title = str(item.get("title") or "").strip()
                desc = re.sub(r"<[^>]+>", " ", str(item.get("description") or ""))
                geo = str(item.get("candidate_required_location") or "").lower()
                item_url = str(item.get("url") or "")

                is_explicit_contract_type = job_type in [
                    "contract",
                    "freelance",
                    "part_time",
                ]

                if geo and not any(
                    term in geo
                    for term in [
                        "worldwide",
                        "anywhere",
                        "global",
                        "apac",
                        "asia",
                        "indonesia",
                        "utc",
                        "gmt",
                    ]
                ):
                    continue

                header_meta = f"{title} | {geo} | {job_type}"
                if is_valid_gig(
                    header_meta,
                    desc,
                    is_freelance_board=is_explicit_contract_type,
                    url=item_url,
                ):
                    matched = extract_matched_skills(f"{title} {desc}")
                    if matched:
                        jobs.append({
                            "source": f"Remotive ({job_type.replace('_', ' ').title() or 'Contract'})",
                            "title": title,
                            "company": str(item.get("company_name") or "Client").strip(),
                            "url": item_url,
                            "date": date_str,
                            "matches": matched,
                            "description": desc[:1500],
                        })
        except Exception as e:
            print(f"[-] Remotive ({cat}) error: {e}")

    print(f"[*] Remotive kontrak/freelance valid: {len(jobs)} listing")
    return jobs


def fetch_remoteok_contracts() -> list:
    """Scout 5: Listing kontrak/freelance/part-time dari feed utama RemoteOK API."""
    jobs = []
    try:
        url = "https://remoteok.com/api"
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        res = resp.json()
        listings = res[1:] if isinstance(res, list) and len(res) > 1 else []

        for item in listings[:150]:
            date_str, is_fresh = parse_date_and_check_fresh(
                item.get("date") or item.get("epoch")
            )
            if not is_fresh:
                continue

            title = str(item.get("position") or "").strip()
            tags = " ".join(str(t) for t in item.get("tags", [])).lower()
            desc = re.sub(r"<[^>]+>", " ", str(item.get("description") or ""))
            location = str(item.get("location") or "").lower()
            # Coba ambil apply_url langsung lebih dulu sebelum URL RemoteOK
            item_url = str(
                item.get("apply_url")
                or item.get("url")
                or f"https://remoteok.com/remote-jobs/{item.get('id')}"
            )

            if location and not any(
                term in location
                for term in [
                    "worldwide",
                    "anywhere",
                    "global",
                    "remote",
                    "apac",
                    "asia",
                ]
            ):
                continue

            is_tagged_contract = any(
                t in tags for t in ["contract", "freelance", "part-time", "part time"]
            )
            header_meta = f"{title} | {location} | {tags}"
            if is_valid_gig(
                header_meta, desc, is_freelance_board=is_tagged_contract, url=item_url
            ):
                matched = extract_matched_skills(f"{title} {tags} {desc}")
                if matched:
                    label = (
                        "RemoteOK (Part-Time/Freelance)"
                        if any(t in tags for t in ["part-time", "part time", "freelance"])
                        else "RemoteOK (Contract)"
                    )
                    jobs.append({
                        "source": label,
                        "title": title,
                        "company": str(item.get("company") or "Client").strip(),
                        "url": item_url,
                        "date": date_str,
                        "matches": matched,
                        "description": desc[:1500],
                    })
    except Exception as e:
        print(f"[-] RemoteOK error: {e}")

    print(f"[*] RemoteOK kontrak/freelance valid: {len(jobs)} listing")
    return jobs


def fetch_wwr_contracts() -> list:
    """Scout 6: Kontrak/part-time DevOps & Programming dari RSS WeWorkRemotely."""
    jobs = []
    feeds = [
        "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
        "https://weworkremotely.com/categories/remote-programming-jobs.rss",
    ]
    seen_links = set()

    for url in feeds:
        try:
            res = requests.get(url, headers=HEADERS, timeout=15)
            res.raise_for_status()
            items = re.findall(r"<item>(.*?)</item>", res.text, re.DOTALL)

            for raw_item in items[:60]:
                pub_m = re.search(r"<pubDate>(.*?)</pubDate>", raw_item, re.DOTALL)
                date_str, is_fresh = parse_date_and_check_fresh(
                    pub_m.group(1).strip() if pub_m else ""
                )
                if not is_fresh:
                    continue

                title_m = re.search(
                    r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>",
                    raw_item,
                    re.DOTALL,
                )
                link_m = re.search(r"<link>(.*?)</link>", raw_item)
                desc_m = re.search(
                    r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>",
                    raw_item,
                    re.DOTALL,
                )
                region_m = re.search(r"<region>(.*?)</region>", raw_item)
                type_m = re.search(r"<type>(.*?)</type>", raw_item)

                title = html.unescape(title_m.group(1)).strip() if title_m else ""
                link = link_m.group(1).strip() if link_m else ""
                if not link or link in seen_links:
                    continue
                seen_links.add(link)

                desc = (
                    re.sub(r"<[^>]+>", " ", html.unescape(desc_m.group(1)))
                    if desc_m
                    else ""
                )
                region = region_m.group(1).strip().lower() if region_m else ""
                job_type = type_m.group(1).strip().lower() if type_m else ""

                if "full-time" in job_type and not CONTRACT_REGEX.search(title):
                    continue

                is_explicit_contract = any(
                    k in job_type for k in ["contract", "freelance", "part-time"]
                )
                header_meta = f"{title} | {region} | {job_type}"
                if is_valid_gig(
                    header_meta, desc, is_freelance_board=is_explicit_contract, url=link
                ):
                    matched = extract_matched_skills(f"{title} {desc}")
                    if matched:
                        jobs.append({
                            "source": f"WeWorkRemotely ({job_type.title() or 'Contract'})",
                            "title": title,
                            "company": (
                                title.split(":")[0].strip() if ":" in title else "WWR Client"
                            ),
                            "url": link,
                            "date": date_str,
                            "matches": matched,
                            "description": desc[:1500],
                        })
        except Exception as e:
            print(f"[-] WWR error: {e}")

    print(f"[*] WeWorkRemotely kontrak valid: {len(jobs)} listing")
    return jobs


def fetch_jobicy_contracts() -> list:
    """Scout 7: Listing kontrak/freelance/part-time DevOps, Cloud & Python dari Jobicy API."""
    jobs = []
    seen_urls = set()
    for tag in ["devops", "cloud", "sysadmin", "python"]:
        try:
            url = f"https://jobicy.com/api/v2/remote-jobs?count=50&tag={tag}"
            resp = requests.get(url, headers=HEADERS, timeout=15)
            resp.raise_for_status()

            for item in resp.json().get("jobs", []):
                item_url = str(item.get("url") or "")
                if not item_url or item_url in seen_urls:
                    continue
                seen_urls.add(item_url)

                date_str, is_fresh = parse_date_and_check_fresh(item.get("pubDate"))
                if not is_fresh:
                    continue

                title = str(item.get("jobTitle") or "").strip()
                job_type = (
                    " ".join(item.get("jobType", [])).lower()
                    if isinstance(item.get("jobType"), list)
                    else str(item.get("jobType") or "").lower()
                )
                geo = str(item.get("jobGeo") or "").lower()
                desc = re.sub(
                    r"<[^>]+>",
                    " ",
                    str(item.get("jobDescription") or item.get("jobExcerpt") or ""),
                )

                if geo and not any(
                    term in geo
                    for term in ["anywhere", "worldwide", "global", "apac", "asia"]
                ):
                    continue

                is_contract_type = any(
                    t in job_type for t in ["contract", "freelance", "part-time"]
                )
                header_meta = f"{title} | {geo} | {job_type}"
                if is_valid_gig(
                    header_meta,
                    desc,
                    is_freelance_board=is_contract_type,
                    url=item_url,
                ):
                    matched = extract_matched_skills(f"{title} {desc}")
                    if matched:
                        jobs.append({
                            "source": f"Jobicy ({job_type.title() or 'Contract'})",
                            "title": title,
                            "company": str(item.get("companyName") or "Client").strip(),
                            "url": item_url,
                            "date": date_str,
                            "matches": matched,
                            "description": desc[:1500],
                        })
        except Exception as e:
            print(f"[-] Jobicy ({tag}) error: {e}")

    print(f"[*] Jobicy kontrak/freelance valid: {len(jobs)} listing")
    return jobs


def fetch_workingnomads_contracts() -> list:
    """Scout 8: Listing kontrak/part-time DevOps & Development dari Working Nomads API."""
    jobs = []
    try:
        url = "https://www.workingnomads.com/api/exposed_jobs/"
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()

        for item in resp.json()[:200]:
            cat = str(item.get("category_name") or "").lower()
            if "devops" not in cat and "system" not in cat and "development" not in cat:
                continue

            date_str, is_fresh = parse_date_and_check_fresh(item.get("pub_date"))
            if not is_fresh:
                continue

            title = str(item.get("title") or "").strip()
            tags = str(item.get("tags") or "").lower()
            location = str(item.get("location") or "").lower()
            desc = re.sub(r"<[^>]+>", " ", str(item.get("description") or ""))
            item_url = str(item.get("url") or "")

            if location and not any(
                term in location
                for term in ["anywhere", "worldwide", "global", "apac", "asia", "remote"]
            ):
                continue

            is_tagged_contract = any(
                t in tags for t in ["contract", "freelance", "part-time", "part time"]
            )
            header_meta = f"{title} | {location} | {tags}"
            if is_valid_gig(
                header_meta, desc, is_freelance_board=is_tagged_contract, url=item_url
            ):
                matched = extract_matched_skills(f"{title} {tags} {desc}")
                if matched:
                    jobs.append({
                        "source": "WorkingNomads (Contract)",
                        "title": title,
                        "company": str(item.get("company_name") or "Client").strip(),
                        "url": item_url,
                        "date": date_str,
                        "matches": matched,
                        "description": desc[:1500],
                    })
    except Exception as e:
        print(f"[-] WorkingNomads error: {e}")

    print(f"[*] WorkingNomads kontrak valid: {len(jobs)} listing")
    return jobs


def fetch_github_bounties_and_gigs() -> list:
    """Scout 9: Issue GitHub publik segar dengan label bounty & bukti reward uang riil (>= $25)."""
    jobs = []
    cutoff_date = (
        datetime.now(timezone.utc) - timedelta(days=MAX_POST_AGE_DAYS)
    ).strftime("%Y-%m-%d")

    queries = [
        f"is:issue is:open label:bounty created:>={cutoff_date} (kubernetes OR terraform OR helm OR docker)",
        f"is:issue is:open label:bounty created:>={cutoff_date} (devops OR openshift OR python OR automation)",
        f'is:issue is:open label:bounty created:>={cutoff_date} "algora.io"',
        f'is:issue is:open label:bounty created:>={cutoff_date} "polar.sh"',
        f'is:issue is:open label:bounty created:>={cutoff_date} "opire.dev"',
        f'is:issue is:open label:bounty created:>={cutoff_date} "issuehunt"',
    ]
    seen_urls = set()

    gh_headers = dict(HEADERS)
    gh_headers["Accept"] = "application/vnd.github+json"
    if GITHUB_TOKEN and GITHUB_TOKEN.strip():
        gh_headers["Authorization"] = f"Bearer {GITHUB_TOKEN.strip()}"

    for q in queries:
        try:
            url = (
                "https://api.github.com/search/issues"
                f"?q={requests.utils.quote(q)}&sort=created&order=desc&per_page=20"
            )
            resp = requests.get(url, headers=gh_headers, timeout=15)
            if resp.status_code in (403, 429):
                print("[-] GitHub Search rate limit tercapai, menghentikan sisa query bounty.")
                break
            resp.raise_for_status()

            for item in resp.json().get("items", []):
                item_url = str(item.get("html_url") or "")
                if not item_url or item_url in seen_urls:
                    continue
                seen_urls.add(item_url)

                date_str, is_fresh = parse_date_and_check_fresh(item.get("created_at"))
                if not is_fresh:
                    continue

                title = str(item.get("title") or "").strip()
                body = str(item.get("body") or "")[:1500]
                labels = [
                    str(lbl.get("name") or "").lower() for lbl in item.get("labels", [])
                ]
                repo_url = str(item.get("repository_url") or "")
                repo_name = (
                    "/".join(repo_url.split("/")[-2:]) if repo_url else "GitHub Repo"
                )

                if any(
                    bad in repo_name.lower()
                    for bad in ("bounty-plaza", "bountyscout", "bounty-hunter")
                ):
                    continue
                if int(item.get("comments") or 0) > 15:
                    continue
                if re.search(
                    r"\banswer\s+the\s+\d+\s+linked\s+questions?\b",
                    title,
                    re.IGNORECASE,
                ):
                    continue

                # Cek label bounty DAN bukti nominal USD/EUR/stablecoin >= $25 di judul, labels, atau isi
                has_bounty_label = any("bounty" in lbl or "$" in lbl for lbl in labels)
                has_bounty_proof = bool(
                    BOUNTY_PROOF_REGEX.search(f"{title}\n{' '.join(labels)}\n{body}")
                )
                if not (has_bounty_label and has_bounty_proof):
                    continue

                if is_valid_gig(title, body, is_freelance_board=True, url=item_url):
                    matched = extract_matched_skills(f"{title} {body}")
                    if matched:
                        jobs.append({
                            "source": "GitHub Verified Bounty",
                            "title": f"[{repo_name}] {title}",
                            "company": repo_name.split("/")[0],
                            "url": item_url,
                            "date": date_str,
                            "matches": matched,
                            "description": body or title,
                        })
            time.sleep(2.0)
        except Exception as e:
            print(f"[-] GitHub Bounty error: {e}")

    print(f"[*] GitHub Verified Bounty valid: {len(jobs)} listing")
    return jobs


def source_priority_score(job: dict) -> int:
    """Prioritaskan klien langsung freelance/part-time di atas job board kontrak umum."""
    src = job.get("source", "").lower()
    if src == "hn seeking freelancer":
        return 4
    if any(
        s in src
        for s in ("reddit r/forhire", "reddit r/freelance_forhire", "reddit r/hiring")
    ):
        return 4
    if "reddit r/" in src or "github verified bounty" in src:
        return 3
    if any(k in src for k in ("part-time", "part time", "freelance")):
        return 2
    return 1


_CACHED_MODELS = None


def get_candidate_models(client) -> list:
    global _CACHED_MODELS
    if _CACHED_MODELS is not None:
        return _CACHED_MODELS

    preferred = [
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ]
    candidate_models = list(preferred)

    try:
        active_models = [m.name.replace("models/", "") for m in client.models.list()]
        for m in active_models:
            ml = m.lower()
            if (
                "gemini" in ml
                and not any(bad in ml for bad in NON_TEXT_MODEL_KEYWORDS)
                and m not in candidate_models
            ):
                candidate_models.append(m)
    except Exception:
        pass

    _CACHED_MODELS = candidate_models
    return _CACHED_MODELS


def generate_with_fallback(
    client,
    prompt: str,
    temperature: float = 0.3,
    retries_per_model: int = 3,
    initial_delay: int = 4,
    json_mode: bool = False,
) -> str:
    """Memanggil Gemini API dengan prioritas model teks aktif terbaru."""
    candidate_models = get_candidate_models(client)

    for model_name in candidate_models:
        use_json_mime = json_mode
        for attempt in range(1, retries_per_model + 1):
            cfg_kwargs = {
                "temperature": temperature,
                "automatic_function_calling": types.AutomaticFunctionCallingConfig(
                    disable=True
                ),
            }
            if use_json_mime:
                cfg_kwargs["response_mime_type"] = "application/json"

            config = types.GenerateContentConfig(**cfg_kwargs)
            try:
                response = client.models.generate_content(
                    model=model_name, contents=prompt, config=config
                )
                if response.text:
                    return response.text.strip()
            except Exception as e:
                err_msg = str(e).lower()
                if use_json_mime and ("mime" in err_msg or "json" in err_msg):
                    use_json_mime = False
                    continue
                if any(
                    k in err_msg
                    for k in ["not found", "404", "deprecated", "limit: 0", "unsupported"]
                ):
                    break
                time.sleep((initial_delay * attempt) + random.uniform(1.0, 2.5))

    raise Exception("Seluruh kandidat model Gemini gagal merespons.")


def agent_quality_control(client, job: dict) -> dict | None:
    """Karyawan 1 (QC Gatekeeper): Mengembalikan None jika gagal parse/API agar tidak hilang permanen."""
    prompt = f"""
You are a strict QC Manager for a Senior Cloud, DevOps & Backend/Automation Side-Gig Sniper pipeline.
The candidate holds a daytime full-time role (GMT+7 / Jakarta) and wants ANY legitimate PAID freelance, part-time, retainer, B2B contract, private client project, or verified cash/crypto bounty gig (NOT limited to open-source; private startup/business paid projects are strongly welcome, as long as they are NOT full-time jobs and NOT scams).

Evaluate this gig:
Title: {job['title']}
Source: {job['source']}
Company/Author: {job.get('company', '')}
Date: {job.get('date', '')}
URL: {job['url']}
Details: {job.get('description', '')[:1200]}

Hard Rejection Rules (MUST score 1-3 and approved: false):
- GitHub issues that merely integrate Polar/Algora/Opire as a product feature/billing SDK without an explicit bounty label or cash reward amount.
- Rewards paid in obscure/custom project crypto tokens (anything other than USD, EUR, USDC, USDT, ETH, or BTC).
- AI bounty honeypot / mirror / spam aggregator repos (e.g., repos like "bounty-plaza", issues mentioning "Automated CI Conformance Mirror", "manual pull requests from human engineers are not reviewed", "Coin Reward", or listing multiple payment platforms together like "algora.io / polar.sh / opire.dev").
- Any full-time role (40 hrs/week, permanent employee, Staff/Principal/Lead full-time position).
- Work proxy scams or identity-sharing schemes (e.g., anonymous Reddit accounts offering $50-$100+/hr for generic consulting without naming a verifiable company, website, or official business contact).
- Deleted, empty, or vague posts lacking concrete technical scope and verifiable client identity.
- Regular open-source GitHub issues in genuine software repos that do NOT explicitly mention a real cash/crypto bounty amount (>= ${MIN_BOUNTY_USD}) or a single official bounty platform (Algora, Polar, Opire, IssueHunt).
- Postings from job seekers ("Seeking...", "For hire", "Looking for a role").
- Unpaid, volunteer, internship, equity-only, revenue-share, deferred payment, $0 bounties, or trivial rewards (< ${MIN_BOUNTY_USD} USD or store/site credits).
- Link-farm/aggregator post, talent agency ad, hidden country restrictions (US/EU/UK only), or requires BYOK paid subscriptions.

Scoring Criteria (1-10):
- Give 8-10 IF:
  1) Clearly a legitimate, verifiable private client, startup, or real software project offering PAID freelance, part-time, hourly, fixed-price project, retainer, or verified bounty (>= ${MIN_BOUNTY_USD}) safe alongside a daytime full-time job (<= 20 hrs/week or async/milestone-based).
  2) Globally remote-friendly (open to APAC/Indonesia, async-first).
  3) Does NOT require paying out-of-pocket for AI subscriptions/API keys (no BYOK).
  4) Clear technical scope matching Cloud/K8s/Terraform/CI-CD/Linux/SRE/Backend/Python/Automation/Data pipelines.
- Give 7 IF:
  1) Legitimate direct-client paid freelance/contract or flexible part-time/advisory role with verifiable client/company details (even if exact hourly rate is negotiated upon discussion), provided it is clearly paid, non-full-time, and does NOT demand strict US/EU synchronous business hours.

Output STRICTLY valid JSON without markdown blocks:
{{"score": 8, "reason": "Alasan singkat dalam bahasa Indonesia (sebutkan kredibilitas klien, estimasi fleksibilitas waktu & kejelasan bayaran)", "approved": true}}
"""
    try:
        raw_res = generate_with_fallback(
            client, prompt, temperature=0.1, json_mode=True
        )
        cleaned = raw_res.replace("```json", "").replace("```", "").strip()
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            raise ValueError("Objek JSON tidak ditemukan di respons AI")
        parsed = json.loads(match.group(0))
        return {
            "score": int(round(float(parsed.get("score", 0)))),
            "reason": str(parsed.get("reason", "-")).strip(),
            "approved": bool(parsed.get("approved", False)),
        }
    except Exception as e:
        print(f"[!] Warning QC gagal diparse ({e}), akan dicoba ulang pada run berikutnya.")
        return None


def strip_markdown_noise(text: str) -> str:
    """Bersihkan simbol markdown bold/italic/backtick yang bocor di plain text Telegram."""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return text.strip()


def agent_solutions_architect(client, job: dict) -> str:
    """Karyawan 2 (Solutions Architect): Meracik pitch plain-text siap copas untuk listing lolos QC."""
    is_bounty = "bounty" in job.get("source", "").lower()
    engagement_instruction = (
        "3. Frame your message as a concise GitHub bounty claim / implementation plan (ready to deliver asynchronously via PR with clean tests)."
        if is_bounty
        else "3. Explicitly frame your availability as an async, milestone-based, or fractional specialist (10–15 hrs/week) so expectations are clear from day one."
    )

    prompt = f"""
You are Riyan Khamdani, a Cloud, DevOps/SRE & Backend Automation Engineer (experienced in Kubernetes, OpenShift, Terraform, AWS/Azure/GCP, CI/CD, Python/API automation, security ops, and AI/Data infra).
Optional portfolio proof point (mention briefly in ONE short phrase ONLY if relevant to security, DevSecOps, CVE triage, automation, Python, or AI workflows): VulnRadar (vulnradar-ai.streamlit.app), an AI-powered autonomous vulnerability triage agent.

Write a sharp, direct B2B async/freelance/part-time pitch for this opportunity:

Source: {job['source']}
Client/Company: {job['company']}
Title: {job['title']}
Matched Skills: {', '.join(job['matches'])}
Details:
{job.get('description', job['title'])}

Rules:
1. NO robotic AI fluff (strictly avoid "Dear hiring manager", "I hope this finds you well", "I am excited to apply", "thrilled").
2. Keep it under 100 words in natural, confident English.
{engagement_instruction}
4. Include 3 concrete technical "micro-audit / execution" bullets tailored specifically to their stack or pain points mentioned in the details (use plain "- " dashes).
5. End with a low-friction async call to action (e.g., offering a quick async architecture audit or brief review).
6. Output PLAIN TEXT ONLY — NO markdown bold (**), NO italics (*), NO code backticks, nothing else.
"""
    raw_pitch = generate_with_fallback(client, prompt, temperature=0.4)
    return strip_markdown_noise(raw_pitch)


def main():
    seen_urls = load_seen_urls()
    seen_set = set(seen_urls)
    print(f"[*] Total history seen URLs: {len(seen_urls)}")

    all_jobs = []
    # Sumber prioritas tinggi khusus klien freelance langsung, part-time, & verified bounty
    all_jobs.extend(fetch_reddit_hiring_gigs())
    all_jobs.extend(fetch_hn_freelance_gigs())
    all_jobs.extend(fetch_himalayas_contracts())
    all_jobs.extend(fetch_github_bounties_and_gigs())
    # Sumber sekunder (job boards remote)
    all_jobs.extend(fetch_remotive_contracts())
    all_jobs.extend(fetch_remoteok_contracts())
    all_jobs.extend(fetch_wwr_contracts())
    all_jobs.extend(fetch_jobicy_contracts())
    all_jobs.extend(fetch_workingnomads_contracts())

    # Deduplikasi URL lintas sumber
    unique_new_jobs = []
    batch_urls = set()
    for job in all_jobs:
        u = job.get("url", "")
        if u and u not in seen_set and u not in batch_urls:
            batch_urls.add(u)
            unique_new_jobs.append(job)

    # Prioritaskan klien langsung freelance/part-time -> sinyal part-time/freelance -> sinyal async
    unique_new_jobs.sort(
        key=lambda j: (
            source_priority_score(j),
            bool(
                FREELANCE_PARTTIME_REGEX.search(
                    f"{j['source']} {j['title']} {j.get('description', '')}"
                )
            ),
            bool(
                ASYNC_PRIORITY_REGEX.search(
                    f"{j['title']} {j.get('description', '')}"
                )
            ),
        ),
        reverse=True,
    )

    print(
        f"[*] Total lolos kurasi awal: {len(all_jobs)}, listing baru: {len(unique_new_jobs)}"
    )

    if not unique_new_jobs:
        print("[!] Tidak ada proyek freelance/part-time aman hari ini. Bot standby.")
        return

    candidates = unique_new_jobs[:MAX_EVAL_PER_RUN]

    if not GEMINI_API_KEY:
        print("[!] GEMINI_API_KEY belum diset. Mengirim mode radar standar...")
        blocks = [
            "<b>⚡ SIDE-GIG SNIPER RADAR (NO-AI FALLBACK)</b>\n====================================\n\n"
        ]
        for idx, job in enumerate(candidates, 1):
            safe_url = html.escape(job["url"], quote=True)
            blocks.append(
                f"<b>{idx}. {html.escape(job['title'])}</b>\n🔗 <a href='{safe_url}'>Apply</a>\n\n"
            )
        if send_telegram_messages(blocks):
            seen_urls.extend(
                [j["url"] for j in candidates if j["url"] not in seen_set]
            )
            save_seen_urls(seen_urls)
        return

    client = genai.Client(api_key=GEMINI_API_KEY)
    approved_gigs = []
    evaluated_urls = []

    for job in candidates:
        print(f"[*] AI mengevaluasi QC: {job['title'][:60]}...")
        try:
            qc = agent_quality_control(client, job)
            if qc is None:
                continue  # Jangan ditandai seen agar dicoba ulang di run berikutnya

            score = qc.get("score", 0)
            reason = qc.get("reason", "-")
            print(f"    -> QC Skor: {score}/10 | {reason}")

            if score >= MIN_QC_SCORE and qc.get("approved", False):
                print("    -> Lolos QC! Meracik async pitch...")
                pitch = agent_solutions_architect(client, job)
                job["ai_pitch"] = pitch
                job["ai_score"] = score
                job["qc_reason"] = reason
                approved_gigs.append(job)

            evaluated_urls.append(job["url"])
            time.sleep(1.5)
        except Exception as e:
            print(f"[-] Gagal memproses kandidat via AI (akan dicoba ulang): {e}")

    if not approved_gigs:
        if evaluated_urls:
            seen_urls.extend([u for u in evaluated_urls if u not in seen_set])
            save_seen_urls(seen_urls)
        print(
            f"🛑 Tidak ada prospek freelance/part-time lolos QC (skor >= {MIN_QC_SCORE}) hari ini. Telegram tidak di-spam."
        )
        return

    blocks = [
        "<b>🎯 FREELANCE &amp; PART-TIME BRIEFING (QC APPROVED)</b>\n"
        f"<i>Aman untuk full-time • Skor ≥ {MIN_QC_SCORE} • Pitch siap copas</i>\n"
        "====================================\n\n"
    ]

    for idx, job in enumerate(approved_gigs, 1):
        tags_formatted = " | ".join(job["matches"])
        safe_url = html.escape(job["url"], quote=True)
        link_line = f"🔗 <a href='{safe_url}'>Direct Apply / Contact</a>"

        # Jika link masih mengarah ke paywall RemoteOK, tambahkan tombol pencarian karier langsung
        if "remoteok.com" in job["url"].lower():
            search_q = requests.utils.quote(
                f"{job['company']} {job['title']} careers"
            )
            direct_search_url = html.escape(
                f"https://www.google.com/search?q={search_q}", quote=True
            )
            link_line += (
                f" | <a href='{direct_search_url}'>Bypass Paywall (Direct Search)</a>"
            )

        blocks.append(
            f"<b>{idx}. [{job['ai_score']}/10] {html.escape(job['title'])}</b>\n"
            f"🏢 <b>Client:</b> {html.escape(job['company'])} | <b>Via:</b> {html.escape(job['source'])}\n"
            f"🎯 <b>Stack:</b> <code>{html.escape(tags_formatted)}</code>\n"
            f"🛡️ <b>QC Note:</b> <i>{html.escape(job['qc_reason'])}</i>\n\n"
            f"📋 <b>Async Pitch Siap Copas:</b>\n"
            f"<blockquote>{html.escape(job['ai_pitch'])}</blockquote>\n"
            f"{link_line}\n\n"
        )

    if send_telegram_messages(blocks):
        seen_urls.extend([u for u in evaluated_urls if u not in seen_set])
        save_seen_urls(seen_urls)
        print(
            f"[✓] Berhasil mengirim {len(approved_gigs)} prospek freelance/part-time ke Telegram."
        )
    else:
        print(
            "[!] Gagal mengirim ke Telegram; seen_urls.json tidak diperbarui agar dicoba ulang."
        )


if __name__ == "__main__":
    main()
