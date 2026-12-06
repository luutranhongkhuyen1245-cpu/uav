#!/usr/bin/env bash
# Exit on error
set -o errexit

# Upgrade pip
pip install --upgrade pip

# Install PyTorch CPU first to save disk space and build time on Render Free
pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu

# Install remaining dependencies
pip install -r requirements.txt

# Run migrations and collect static files
python fire_detection/manage.py collectstatic --no-input
python fire_detection/manage.py migrate

# Create initial Admin user if not exists (needed on Render Free where Shell is locked)
python fire_detection/manage.py shell << 'EOF'
import os
from django.contrib.auth import get_user_model

User = get_user_model()
email = os.environ.get("ADMIN_EMAIL")
password = os.environ.get("ADMIN_PASSWORD")

if email and password and not User.objects.filter(email=email).exists():
    User.objects.create_superuser(
        email=email,
        password=password,
        user_type="admin",
        is_active=True,
    )
    print(f"Created initial admin account: {email}")
EOF
