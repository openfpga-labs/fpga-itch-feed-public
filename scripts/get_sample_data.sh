#!/bin/sh
# Download the first part of a NASDAQ ITCH 5.0 sample file into data/raw/ (git-ignored).
#   scripts/get_sample_data.sh [bytes]     default 209715200 (200 MB); the whole file is 3.66 GB
# Then: python scripts/make_replay_slice.py data/raw/07302019.part.gz AAPL MSFT SPY
set -e
BYTES=${1:-209715200}
URL="https://emi.nasdaq.com/ITCH/Nasdaq%20ITCH/07302019.NASDAQ_ITCH50.gz"
mkdir -p data/raw
curl -f -s -r "0-$((BYTES - 1))" -o data/raw/07302019.part.gz "$URL"
ls -l data/raw/07302019.part.gz
