# Copy to env.sh in the lab root, then: source ./env.sh
export AWS_REGION=us-west-2
export AWS_DEFAULT_REGION="$AWS_REGION"
# Moonshot AI Kimi K3.1 Pro - Highspeed, US cross-region inference profile.
export BEDROCK_MODEL_ID=us.moonshotai.kimi-k3.1
# 4096 is a conservative output cap for this model; raise it after checking the model card.
export MODEL_MAX_TOKENS=4096
# Leave unset unless the chosen model accepts this parameter.
export MODEL_TEMPERATURE=
export MODEL_ADDITIONAL_FIELDS='{}'
export MODEL_CACHING=auto
export PYTHONDONTWRITEBYTECODE=1
export PIP_CACHE_DIR="$PWD/.cache/pip"
export UV_CACHE_DIR="$PWD/.cache/uv"
export UV_PYTHON_INSTALL_DIR="$PWD/.cache/uv-python"
export XDG_CACHE_HOME="$PWD/.cache"
export TMPDIR="$PWD/.task_tmp"
export TEMP="$TMPDIR"
export TMP="$TMPDIR"
mkdir -p "$TMPDIR"
# Use the EC2 instance role in the cloud. For local temporary credentials, use
# the usual AWS credential chain; never put fixed access keys in this file.
