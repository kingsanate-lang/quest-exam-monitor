# Quest Twice-Daily Govt Exam Monitor (GitHub Actions + Apify Fallback)

Monitors **35 Indian government exam commissions** twice daily at **8:00 AM IST** and **6:00 PM IST** (even while your phone and laptop are off) for **every update type**:
- `[RECRUITMENT]` — New advertisements, vacancies, application extensions
- `[ADMIT CARD]` — e-Admit cards, call letters, exam city intimation slips
- `[ANSWER KEY]` — Provisional/final answer keys, response sheets, objections
- `[RESULT]` — Written results, merit lists, cutoffs, marks, DV schedules
- `[NOTICE]` — Corrigendums, exam calendars, schedules, syllabus, postponements

## Commissions Included (35 Total, Split into 3 Clean Emails)
1. **Central & Banking (6):** UPSC, SSC, IBPS, SBI, RBI, NABARD
2. **Northeast State PSCs (8):** Meghalaya, Mizoram, Assam, Arunachal Pradesh, Manipur, Nagaland, Sikkim, Tripura
3. **Rest of India State PSCs (21):** Andhra Pradesh, Bihar, Chhattisgarh, Goa, Gujarat, Haryana, Himachal Pradesh, Jammu & Kashmir, Jharkhand, Karnataka, Kerala, Madhya Pradesh, Maharashtra, Odisha, Punjab, Rajasthan, Tamil Nadu, Telangana, Uttar Pradesh, Uttarakhand, West Bengal

---

## 5-Minute Setup (No Coding or Terminal Needed)

### 1. Create a Private GitHub Repository
1. Go to `https://github.com/new`.
2. Name it `quest-exam-monitor`, choose **Private**, and click **Create repository**.

### 2. Upload All Extracted Files
1. Extract this `.zip` file on your device.
2. Make sure hidden files/folders are visible so you see the `.github` folder.
3. On your new empty GitHub repo page, click **uploading an existing file**, drag and drop all files (`monitor.py`, `portals.json`, `requirements.txt`, `README.md`, and the `.github` folder), and click **Commit changes**.

### 3. Prepare Your Keys
- **Gmail App Password:** Google Account → **Security** → turn on **2-Step Verification** → search **App passwords** → create one named `Quest Exam Bot` → copy the 16-character password (remove spaces).
- **Apify API Token (Free ₹0 Plan):** Sign up at `https://apify.com` → **Settings → API & Integrations** → copy your **Personal API token**.

### 4. Add 4 GitHub Secrets
Open your repo → **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret Name | Value |
| :--- | :--- |
| `SENDER_EMAIL` | Your Gmail address |
| `SENDER_APP_PASSWORD` | Your 16-character Gmail App Password |
| `RECEIVER_EMAIL` | Email inbox where you want digests & failure alerts |
| `APIFY_API_TOKEN` | Your Apify Personal API token (used ONLY when a portal blocks GitHub) |

### 5. Activate & Test
1. Open the **Actions** tab in your repo.
2. Click **Quest Twice-Daily Govt Exam Monitor** → **Run workflow**.
3. Within 2–4 minutes, you will receive a **"Setup Complete"** email confirming how many portals loaded directly, which ones used Apify, and if any portal URL needs adjustment.

---

## How to Add, Edit, or Remove Portals Later
Open `portals.json` directly on GitHub (click the pencil **Edit** icon) and add or update any URL under `"groups"`. You can also adjust `"max_apify_calls_per_run"` (default `10`) to keep your Apify `$5/month` free credit safe all month.
