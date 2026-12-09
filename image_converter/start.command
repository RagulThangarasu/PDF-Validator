#!/bin/bash
# Double-click to start the image converter.
cd "$(dirname "$0")"
PY=""
for c in ./.venv/bin/python ../pdf_validator/.venv/bin/python python3; do
  if "$c" -c "import PIL, pymupdf" 2>/dev/null; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "First run: installing Pillow and PyMuPDF..."
  python3 -m venv .venv && ./.venv/bin/pip install -q -r requirements.txt && PY=./.venv/bin/python
fi
exec "$PY" server.py
