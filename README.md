# Emergency Blood Donor Helper

A Flask + SQLite web app that connects blood donors with patients in emergencies.

## Features
- Donor registration (age 18-65, 10-digit phone, duplicate check by phone)
- Log donations with a 90-day cooldown between donations
- Emergency blood requests (demo SMS alert to matching donors)
- Live blood stock per blood group (low stock shown in red)
- Records page with blood group and city filters
- Admin login: only the admin can mark requests fulfilled, delete donors,
  remove units, and see full phone numbers

## How to run
1. Install Python 3.9+
2. Install the libraries:  `pip install -r requirements.txt`
3. Start the app:  `python app.py`
4. Open http://127.0.0.1:5000 in your browser

The database file `blood_bank.db` is created automatically on first run.

## Admin login (demo)
Username: `admin`   Password: `admin123`
(Set the `ADMIN_PASSWORD` and `SECRET_KEY` environment variables for real use.)

## Project structure
- `app.py` - all routes and database logic
- `templates/` - HTML pages (all extend `base.html`)
- `blood_bank.db` - SQLite database
