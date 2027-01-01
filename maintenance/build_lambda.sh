#!/usr/bin/env bash
# Builds dist/maintenance.zip, the package of the backup and migration functions: the locked dependencies,
# the code, the migrations, and pg_dump and pg_restore 18 with their libraries. Needs docker.
# The binaries are for the Lambda runtime (Python 3.12, x86_64), whatever this machine runs.
# boto3 is left out: the runtime has it.
set -euo pipefail
cd "$(dirname "$0")/.."

build="$(mktemp -d)"
archive="$PWD/dist/maintenance.zip"
max_mb=250  # Lambda's limit for an unzipped package
mkdir -p dist

uv export --quiet --frozen --only-group maintenance-lambda --no-hashes --output-file "$build/requirements.txt" >/dev/null
uv pip install --quiet --target "$build/package" --python-version 3.12 --python-platform x86_64-manylinux_2_28 \
  --only-binary :all: --requirement "$build/requirements.txt"
cp -r bot maintenance migrations alembic.ini "$build/package/"

# Amazon Linux has no PostgreSQL 18, and pg_dump must not be older than the server. PostgreSQL's own
# package for RHEL 9 fits: the same glibc. The libraries come with it, from an image of the same system.
# To update: change the version and both sums, and the image to the matching release.
postgres=18.7-1PGDG.rhel9.7.x86_64
repository=https://download.postgresql.org/pub/repos/yum/18/redhat/rhel-9-x86_64
image=almalinux:9.7@sha256:2d57aea965da8fbda97736ec5125c1b683ce271438038ea1906b2391e89b77d2
mkdir -p "$build/rpms" "$build/package/pg/lib"
for package in postgresql18 postgresql18-libs; do
  curl --fail --silent --show-error --location --retry 3 \
    --output "$build/rpms/$package.rpm" "$repository/$package-$postgres.rpm"
done
(cd "$build/rpms" && sha256sum --check --quiet) <<'SUMS'
876a8e8c3fc5556b11e88fa61dfb1abcbbbbfb9d05764e1300668814e0187159  postgresql18.rpm
f876891a9ccbce96627871e78c91b914f661be7a5376f2359168992a3030185a  postgresql18-libs.rpm
SUMS
# glibc's own libraries stay out: they must be the runtime's.
docker run --rm --platform linux/amd64 --network none --env OWNER="$(id -u):$(id -g)" \
  --volume "$build/rpms:/rpms:ro" --volume "$build/package/pg:/pg" "$image" bash -euo pipefail -c '
    rpm --install --nodeps --nosignature /rpms/*.rpm
    cp /usr/pgsql-18/bin/pg_dump /usr/pgsql-18/bin/pg_restore /pg/
    ldd /pg/pg_dump /pg/pg_restore | awk "/=> \//{print \$3}" | grep -vE "/lib(c|m|resolv|dl|rt|pthread)\.so" | sort -u | xargs cp -Lt /pg/lib
    chown -R "$OWNER" /pg'

find "$build/package" -type f -name '*.pyc' -delete
# Lambda needs read access for everyone; mktemp makes the folder private.
chmod -R a+rX "$build/package"

size_mb=$(( $(du -sb "$build/package" | cut -f1) / 1048576 ))
if (( size_mb >= max_mb )); then
  echo "build_lambda: ${size_mb} MB unzipped, the limit is ${max_mb} MB" >&2
  exit 1
fi

# `python3 -m zipfile` keeps the file modes, so the programs stay executable.
(cd "$build/package" && python3 -m zipfile -c "$archive" ./*)

# The package is used as Lambda will: unpacked in the runtime's image, by a user without rights.
docker run --rm --platform linux/amd64 --entrypoint bash --user 1000 --env LD_LIBRARY_PATH=/tmp/package/pg/lib \
  --volume "$archive:/maintenance.zip:ro" public.ecr.aws/lambda/python:3.12 -euo pipefail -c '
    python3 -c "
import os, zipfile
with zipfile.ZipFile(\"/maintenance.zip\") as z:
    z.extractall(\"/tmp/package\")
    for entry in z.infolist():
        os.chmod(\"/tmp/package/\" + entry.filename, entry.external_attr >> 16)"
    /tmp/package/pg/pg_dump --version
    /tmp/package/pg/pg_restore --version'
echo "dist/maintenance.zip: ${size_mb} MB unzipped, $(( $(stat -c %s "$archive") / 1048576 )) MB zipped"
