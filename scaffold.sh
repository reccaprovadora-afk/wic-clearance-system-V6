#!/usr/bin/env bash
# scaffold.sh - creates the complete wic-clearance/ directory tree (empty files are
# only created when missing, so it is safe to re-run after you have pasted code in).
#
# Usage:   bash scaffold.sh [path/to/your/logo.jpg]
set -euo pipefail

ROOT="wic-clearance"

DIRS=(
  "instance"
  "routes"
  "static/css"
  "static/js"
  "static/forms"
  "static/uploads/clearance"
  "static/uploads/reviews"
  "templates/public"
  "templates/errors"
  "templates/student"
  "templates/staff"
  "templates/admin"
  "templates/shared"
)

FILES=(
  "app.py"
  "auth.py"
  "database.py"
  "seed.py"
  "requirements.txt"
  "README.md"
  "routes/__init__.py"
  "routes/common.py"
  "routes/public.py"
  "routes/student.py"
  "routes/staff.py"
  "routes/admin.py"
  "static/css/style.css"
  "static/js/app.js"
  "templates/base.html"
  "templates/_macros.html"
  "templates/portal.html"
  "templates/public/landing.html"
  "templates/public/login.html"
  "templates/public/verify.html"
  "templates/errors/error.html"
  "templates/student/dashboard.html"
  "templates/student/clearance.html"
  "templates/student/cor.html"
  "templates/student/ledger.html"
  "templates/student/requests.html"
  "templates/student/archive.html"
  "templates/staff/dashboard.html"
  "templates/admin/dashboard.html"
  "templates/admin/enrollment.html"
  "templates/admin/students.html"
  "templates/admin/import.html"
  "templates/admin/accounts.html"
  "templates/admin/structure.html"
  "templates/admin/terms.html"
  "templates/admin/audit.html"
  "templates/admin/system.html"
  "templates/shared/roster.html"
  "templates/shared/student_detail.html"
  "templates/shared/queue.html"
  "templates/shared/requests.html"
  "templates/shared/notifications.html"
  "templates/shared/print_cor.html"
  "templates/shared/print_clearance.html"
)

for d in "${DIRS[@]}"; do mkdir -p "$ROOT/$d"; done
for f in "${FILES[@]}"; do [ -f "$ROOT/$f" ] || : > "$ROOT/$f"; done

# keep the upload folders in git while ignoring their contents
for d in static/uploads/clearance static/uploads/reviews static/forms instance; do
  [ -f "$ROOT/$d/.gitkeep" ] || : > "$ROOT/$d/.gitkeep"
done

if [ ! -f "$ROOT/.gitignore" ]; then
  cat > "$ROOT/.gitignore" <<'EOF'
__pycache__/
*.pyc
.venv/
venv/
.env
instance/*.db
instance/*.db-wal
instance/*.db-shm
static/uploads/clearance/*
static/uploads/reviews/*
!static/uploads/clearance/.gitkeep
!static/uploads/reviews/.gitkeep
static/forms/*.pdf
EOF
fi

if [ "${1:-}" != "" ] && [ -f "$1" ]; then
  cp "$1" "$ROOT/static/logo.jpg"
  echo "Logo copied to $ROOT/static/logo.jpg"
else
  echo "Reminder: place your logo at $ROOT/static/logo.jpg (an inline SVG monogram is used if it is missing)."
fi

echo
echo "Created $ROOT/ with $(find "$ROOT" -type f | wc -l) files."
command -v tree >/dev/null 2>&1 && tree -a -I '__pycache__|.git' "$ROOT" || find "$ROOT" | sort
