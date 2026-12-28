#!/bin/bash
# Publish HolmesGPT to PyPI
# Usage: ./scripts/publish-pypi.sh [version]
# If no version is provided, it will use the latest git tag

set -e

# Get version from argument or latest git tag
VERSION=${1:-$(git describe --tags --abbrev=0)}

if [ -z "$VERSION" ]; then
    echo "Error: No version provided and no git tags found"
    echo "Usage: $0 [version]"
    exit 1
fi

echo "Publishing HolmesGPT version: $VERSION"

# Check if PYPI_TOKEN is set
if [ -z "$PYPI_TOKEN" ]; then
    echo "Error: PYPI_TOKEN environment variable is not set"
    echo "Please set PYPI_TOKEN to your PyPI API token"
    exit 1
fi

# Check if Poetry is installed
if ! command -v poetry &> /dev/null; then
    echo "Error: Poetry is not installed"
    echo "Please install Poetry first: https://python-poetry.org/docs/#installation"
    exit 1
fi

# Ask for confirmation
echo "This will:"
echo "  1. Update version in holmes/__init__.py and pyproject.toml to $VERSION"
echo "  2. Build the package, check its files, and publish it to PyPI"
echo "  3. Restore original files"
echo ""
read -p "Are you sure you want to publish version $VERSION to PyPI? (y/N): " -n 1 -r
echo ""

if [[ ! $REPLY =~ ^[Yy]$ ]]; then
    echo "Aborted."
    exit 1
fi

# Keep the originals outside the repo: anything left in holmes/ would be packaged.
backup=$(mktemp -d)
cp holmes/__init__.py pyproject.toml "$backup/"
restore() {
    echo "Restoring original files..."
    cp "$backup/__init__.py" holmes/__init__.py
    cp "$backup/pyproject.toml" pyproject.toml
    rm -rf "$backup"
}
trap restore EXIT

# Update package version using sed (same as CI workflows)
echo "Updating package version to $VERSION..."
sed 's/__version__ = .*/__version__ = "'$VERSION'"/g' "$backup/__init__.py" > holmes/__init__.py
sed 's/version = "0.0.0"/version = "'$VERSION'"/g' "$backup/pyproject.toml" > pyproject.toml

# Install dependencies (Poetry will use its own virtualenv)
echo "Installing dependencies..."
poetry install --no-root

echo "Building..."
rm -rf dist
poetry build
python3 scripts/check_package_files.py dist/*

echo "Publishing to PyPI..."
poetry publish -u __token__ -p $PYPI_TOKEN

echo "Successfully published HolmesGPT $VERSION to PyPI!"
