THIS_DIR := $(patsubst %/,%,$(dir $(lastword $(MAKEFILE_LIST))))
BIN_DIR := $(THIS_DIR)/bin
TMP_DIR := $(THIS_DIR)/tmp

# Allow override via environment: RG_VERSION=15.0.0 make download-ripgrep
RG_VERSION ?= 15.0.0
# Optional sha256 of the downloaded archive; defaults to the official
# ripgrep 15.0.0 release checksums below (assigned after RG_TARGET mapping).
RG_SHA256 ?=
OS := $(shell uname -s)
ARCH := $(shell uname -m | tr '[:upper:]' '[:lower:]')
RG_ARCHIVE_EXT := tar.gz
RG_ARCHIVE_BIN := rg
RG_BIN_SUFFIX :=

# Map OS/ARCH to ripgrep TARGET name
# See: https://github.com/BurntSushi/ripgrep/releases
ifeq ($(OS),Darwin)
  ifeq ($(ARCH),arm64)
    RG_TARGET := aarch64-apple-darwin
  else ifeq ($(ARCH),x86_64)
    RG_TARGET := x86_64-apple-darwin
  else
    $(error Unsupported macOS architecture: $(ARCH))
  endif
else ifeq ($(OS),Linux)
  ifeq ($(ARCH),x86_64)
    RG_TARGET := x86_64-unknown-linux-musl
  else ifeq ($(ARCH),aarch64)
    RG_TARGET := aarch64-unknown-linux-gnu
  else ifeq ($(ARCH),armv7l)
    RG_TARGET := armv7-unknown-linux-gnueabihf
  else
    $(error Unsupported Linux architecture: $(ARCH))
  endif
else ifneq (,$(filter MSYS% MINGW%,$(OS)))
  ifeq ($(ARCH),x86_64)
    RG_TARGET := x86_64-pc-windows-msvc
  else ifeq ($(ARCH),aarch64)
    RG_TARGET := aarch64-pc-windows-msvc
  else
    $(error Unsupported Windows architecture: $(ARCH))
  endif
  RG_ARCHIVE_EXT := zip
  RG_ARCHIVE_BIN := rg.exe
  RG_BIN_SUFFIX := .exe
else
  $(error Unsupported OS: $(OS))
endif

RG_ARCHIVE := ripgrep-$(RG_VERSION)-$(RG_TARGET).$(RG_ARCHIVE_EXT)
RG_URL := https://github.com/BurntSushi/ripgrep/releases/download/$(RG_VERSION)/$(RG_ARCHIVE)

# Default to the official release SHA-256 unless the caller overrides it.
ifeq ($(origin RG_SHA256), file)
  ifeq ($(RG_TARGET),aarch64-apple-darwin)
    override RG_SHA256 := 98bb2e61e7277ba0ea72d2ae2592497fd8d2940934a16b122448d302a6637e3b
  else ifeq ($(RG_TARGET),x86_64-apple-darwin)
    override RG_SHA256 := 44128c733d127ddbda461e01225a68b5f9997cfe7635242a797f645ca674a71a
  else ifeq ($(RG_TARGET),x86_64-unknown-linux-musl)
    override RG_SHA256 := 253ad0fd5fef0d64cba56c70dccdacc1916d4ed70ad057cc525fcdb0c3bbd2a7
  else ifeq ($(RG_TARGET),aarch64-unknown-linux-gnu)
    override RG_SHA256 := 15f8cc2fab12d88491c54d49f38589922a9d6a7353c29b0a0856727bcdf80754
  else ifeq ($(RG_TARGET),armv7-unknown-linux-gnueabihf)
    override RG_SHA256 := 126182ae4c85892546aaabc406f2f9271c609ec7fd6603055783456b339a8f9e
  else ifeq ($(RG_TARGET),x86_64-pc-windows-msvc)
    override RG_SHA256 := 21a98bf42c4da97ca543c010e764cc6dec8b9b7538d05f8d21874016385e0860
  else ifeq ($(RG_TARGET),aarch64-pc-windows-msvc)
    override RG_SHA256 := 572709c8770cb7f9385d725cb06d2bcd9537ec24d4dd17b1be1d65a876f8b591
  endif
endif


.PHONY: download-ripgrep
download-ripgrep:
	@echo "==> Ensuring ripgrep is installed"
	@if [ -z "$(RG_SHA256)" ]; then \
		echo "Error: RG_SHA256 is unset for $(RG_TARGET); refusing to download an unverified archive" >&2; \
		exit 1; \
	fi
	@set -e; \
	if [ -f "$(BIN_DIR)/rg$(RG_BIN_SUFFIX)" ]; then \
		echo "rg already installed at $(BIN_DIR)/rg$(RG_BIN_SUFFIX)"; \
	else \
		echo "Downloading ripgrep $(RG_VERSION) from: $(RG_URL)"; \
		mkdir -p "$(BIN_DIR)" "$(TMP_DIR)"; \
		ARCHIVE_PATH="$(TMP_DIR)/$(RG_ARCHIVE)"; \
		rm -f "$$ARCHIVE_PATH"; \
		if command -v curl >/dev/null 2>&1; then \
			curl -L --fail -o "$$ARCHIVE_PATH" "$(RG_URL)"; \
		elif command -v wget >/dev/null 2>&1; then \
			wget -O "$$ARCHIVE_PATH" "$(RG_URL)"; \
		else \
			echo "Error: neither curl nor wget is available" >&2; \
			exit 1; \
		fi; \
		echo "Verifying ripgrep archive checksum"; \
		RG_SHA256_EXPECT="$(RG_SHA256)" RG_ARCHIVE="$$ARCHIVE_PATH" python3 -c 'import hashlib,os,sys; got=hashlib.sha256(open(os.environ["RG_ARCHIVE"],"rb").read()).hexdigest(); sys.exit(0) if got==os.environ["RG_SHA256_EXPECT"] else sys.exit("checksum mismatch: "+got)'; \
		if [ "$(RG_ARCHIVE_EXT)" = "zip" ]; then \
			ARCHIVE_PATH="$$ARCHIVE_PATH" TMP_DIR="$(TMP_DIR)" python3 -c "import os, zipfile; zipfile.ZipFile(os.environ['ARCHIVE_PATH']).extractall(os.environ['TMP_DIR'])"; \
		else \
			tar -xzf "$$ARCHIVE_PATH" -C "$(TMP_DIR)"; \
		fi; \
		SRC_PATH="$(TMP_DIR)/ripgrep-$(RG_VERSION)-$(RG_TARGET)/$(RG_ARCHIVE_BIN)"; \
		DST_PATH="$(BIN_DIR)/rg$(RG_BIN_SUFFIX)"; \
		STAGED_PATH="$(BIN_DIR)/.rg$(RG_BIN_SUFFIX).staged"; \
		rm -f "$$STAGED_PATH"; \
		cp "$$SRC_PATH" "$$STAGED_PATH"; \
		chmod +x "$$STAGED_PATH"; \
		mv -f "$$STAGED_PATH" "$$DST_PATH"; \
		echo "rg installed at $$DST_PATH"; \
	fi


# Portable shell shipped for Windows machines without Git for Windows.
#
# Installed as `sh.exe` on purpose: kimo-cli invokes the shell as
# `<path> -c <command>`, and busybox dispatches on argv[0] — a copy still named
# busybox.exe would look for an applet called "-c".
#
# Unlike ripgrep this is fetched for the *target*, not the build host: the
# Windows installer can be staged from macOS or Linux, and the binary has to be
# in the source tree either way. Default target matches the installer's
# x86_64 build (packaging/build_windows.py); pass BUSYBOX_ARCH=arm64 for
# Windows-on-ARM.
#
# Both defaults are the Unicode builds: without them busybox mangles non-ASCII
# paths and output, which is not optional for CJK users. They need Windows 10
# 1903 or newer — older hosts still have git-bash and KIMO_CLI_SHELL_PATH.
#
# Checksums are upstream's, from https://frippery.org/files/busybox/SHA256SUM
# (PGP-signed as SHA256SUM.sig). Verify the signature before bumping the pin.
BUSYBOX_VERSION ?= FRP-6075-g169694ebd
BUSYBOX_ARCH ?= x86_64
ifeq ($(BUSYBOX_ARCH),x86_64)
  BUSYBOX_FILE := busybox-w64u-$(BUSYBOX_VERSION).exe
  BUSYBOX_SHA256 := 6e263d154d8548d1eb936f65d1d8312c80df31c45974e48d6335e4dcc0f4f34c
else ifeq ($(BUSYBOX_ARCH),arm64)
  BUSYBOX_FILE := busybox-w64a-$(BUSYBOX_VERSION).exe
  BUSYBOX_SHA256 := e67f873d19d58c535cc9f0c4965ffd622e19b7bab87e3da89cb2185fb54464d7
else
  $(error Unsupported BUSYBOX_ARCH: $(BUSYBOX_ARCH) (expected x86_64 or arm64))
endif
BUSYBOX_URL ?= https://frippery.org/files/busybox/$(BUSYBOX_FILE)

.PHONY: download-busybox
download-busybox:
	@echo "==> Ensuring portable shell (busybox) is installed"
	@set -e; \
	DST_PATH="$(BIN_DIR)/sh.exe"; \
	if [ -f "$$DST_PATH" ] && DOWNLOAD_PATH="$$DST_PATH" EXPECTED="$(BUSYBOX_SHA256)" python3 -c "import hashlib, os, sys; d=hashlib.sha256(open(os.environ['DOWNLOAD_PATH'],'rb').read()).hexdigest(); sys.exit(0) if d==os.environ['EXPECTED'] else sys.exit(1)"; then \
		echo "sh.exe already installed at $$DST_PATH"; \
	else \
		echo "Downloading busybox $(BUSYBOX_VERSION) ($(BUSYBOX_ARCH)) from: $(BUSYBOX_URL)"; \
		mkdir -p "$(BIN_DIR)" "$(TMP_DIR)"; \
		DOWNLOAD_PATH="$(TMP_DIR)/$(BUSYBOX_FILE)"; \
		rm -f "$$DOWNLOAD_PATH"; \
		if command -v curl >/dev/null 2>&1; then \
			curl -L --fail -o "$$DOWNLOAD_PATH" "$(BUSYBOX_URL)"; \
		elif command -v wget >/dev/null 2>&1; then \
			wget -O "$$DOWNLOAD_PATH" "$(BUSYBOX_URL)"; \
		else \
			echo "Error: neither curl nor wget is available" >&2; \
			exit 1; \
		fi; \
		DOWNLOAD_PATH="$$DOWNLOAD_PATH" EXPECTED="$(BUSYBOX_SHA256)" python3 -c "import hashlib, os, sys; d=hashlib.sha256(open(os.environ['DOWNLOAD_PATH'],'rb').read()).hexdigest(); sys.exit(0) if d==os.environ['EXPECTED'] else sys.exit('sha256 mismatch: got %s' % d)" || exit 1; \
		STAGED_PATH="$(BIN_DIR)/.sh.exe.staged"; \
		rm -f "$$STAGED_PATH"; \
		cp "$$DOWNLOAD_PATH" "$$STAGED_PATH"; \
		chmod +x "$$STAGED_PATH"; \
		mv -f "$$STAGED_PATH" "$$DST_PATH"; \
		echo "sh.exe installed at $$DST_PATH"; \
	fi


.PHONY: download-deps
download-deps: download-ripgrep download-busybox
