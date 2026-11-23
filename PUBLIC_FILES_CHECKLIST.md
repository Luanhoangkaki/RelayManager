# Danh sách file sẽ đưa lên GitHub Public

Tài liệu này liệt kê tất cả các file sẽ được commit lên GitHub Public repository, đã được rà soát an toàn.

## ✅ File nguồn Python (Source Code)

- `app/__init__.py`
- `app/main.py`
- `app/monitor.py`
- `app/register_server.py`
- `app/remote_worker.py`
- `app/update_panel.py` ⭐ **Module mới**

## ✅ Templates (HTML)

- `templates/base.html`
- `templates/backups.html`
- `templates/cloudflare_domains.html`
- `templates/dashboard.html`
- `templates/dns_pools.html`
- `templates/docs.html`
- `templates/groups.html`
- `templates/history.html`
- `templates/locals.html`
- `templates/login.html`
- `templates/notifications.html`
- `templates/remote_install_log_detail.html`
- `templates/remote_install_logs.html`
- `templates/remote_jobs.html`
- `templates/run_command.html`
- `templates/servers.html`
- `templates/settings.html`
- `templates/ssh_keys.html`
- `templates/system_logs.html`
- `templates/update_panel.html` ⭐ **Template mới**
- `templates/vps_status.html`

## ✅ Static files (CSS/JS)

- `static/app.css`
- `static/update-panel.css` ⭐ **CSS mới**
- `static/v7.css`
- `static/v8.css`
- `static/v8.js`

## ✅ Tests

- `tests/test_update_panel.py` ⭐ **Test suite mới**

## ✅ Documentation

- `docs/DEPLOY_FIRST.md` ⭐ **Hướng dẫn cài đặt lần đầu**
- `docs/UPDATE_EXISTING.md` ⭐ **Hướng dẫn chuyển từ Git sang Tarball**
- `docs/UPDATE_NEXT.md` ⭐ **Hướng dẫn sử dụng Update Panel**

## ✅ Configuration files

- `.gitignore` ⭐ **Bảo vệ secrets và runtime data**
- `requirements.txt` ⭐ **Python dependencies**
- `VERSION` (chứa: `v8.9.9.65`)
- `gunicorn_config.py` (nếu có)
- `README.md` (nếu có)

## ❌ KHÔNG BAO GIỜ commit các file sau

### Secrets & Credentials
- `config/` (toàn bộ thư mục)
  - `config/api-token`
  - `config/admin-password.hash`
  - `config/session-secret`
  - `config/probe-token`
  - `config/nyanpass-install-command`
  - `config/system-settings.json`
  - `config/ssh-keys/` (tất cả SSH private keys)

### Runtime Data
- `data/` (toàn bộ thư mục)
- `*.db`, `*.sqlite`, `*.sqlite3` (database files)
- `logs/` (log files)
- `backups/` (backup tarballs)

### Python Environment
- `venv/`, `.venv/`, `env/` (virtual environment)
- `__pycache__/` (Python cache)
- `*.pyc`, `*.pyo` (compiled Python)
- `.pytest_cache/` (pytest cache)

### Development
- `.vscode/` (VS Code settings)
- `.idea/` (JetBrains IDEs)
- `.claude/` (Claude Code settings)
- `*.bak`, `*.orig`, `*.old`, `*.backup*` (backup files)
- `app/main.py.backup-*` (backup của main.py)
- `templates/*.before-*` (backup templates)

### OS & Editor
- `.DS_Store` (macOS)
- `Thumbs.db` (Windows)
- `*.swp`, `*.swo`, `*~` (Vim/editor temp files)

## 🔍 Rà soát an toàn đã thực hiện

### 1. Secret scanning
Đã quét các pattern:
- ❌ `ghp_*`, `github_pat_*` (GitHub tokens) → Không tìm thấy trong source code
- ❌ `sk-*` (OpenAI API keys) → Không tìm thấy
- ❌ `AKIA*` (AWS keys) → Không tìm thấy
- ❌ `-----BEGIN` (Private keys) → Chỉ có trong docs (ví dụ)

### 2. Placeholder tokens trong docs
- `docs/DEPLOY_FIRST.md`: `ghp_YOUR_TOKEN_HERE`, `YOUR_PASSWORD` → ✅ Placeholder rõ ràng
- `templates/update_panel.html`: `ghp_... hoặc github_pat_...` → ✅ Placeholder trong form

### 3. Database & Runtime data
- ❌ `*.db` files → Bị .gitignore bảo vệ
- ❌ `data/`, `logs/`, `backups/` → Bị .gitignore bảo vệ

### 4. Source code không chứa hardcoded secrets
- ✅ Tất cả secrets đọc từ `config/` directory
- ✅ Token được mã hóa bằng Fernet cipher
- ✅ Không có hardcoded password, API key, SSH key

## 📊 Thống kê file

| Loại | Số lượng | Tổng dung lượng |
|------|----------|-----------------|
| Python source | 6 files | ~250 KB |
| Templates | 20 files | ~150 KB |
| Static files | 5 files | ~50 KB |
| Tests | 1 file | ~15 KB |
| Docs | 3 files | ~30 KB |
| Config | 3 files | <5 KB |

**Tổng cộng**: ~38 files sẽ được public, tổng dung lượng ~500 KB

## ⚠️ Lưu ý trước khi commit

1. **Xóa backup files**: Xóa các file `*.bak`, `*.before-*`, `*.orig` trước khi commit
2. **Kiểm tra config/**: Đảm bảo không có file config/ nào bị stage nhầm
3. **Test .gitignore**: Chạy `git status` và kiểm tra không có file nhạy cảm xuất hiện
4. **Xóa __pycache__**: Xóa tất cả thư mục __pycache__ trước khi commit

## 🚀 Lệnh chuẩn bị commit (Windows Git Bash)

```bash
cd C:\relay-manager-source\relay-manager

# Xóa backup files bằng Git Bash
for ext in bak orig old; do
  find . -name "*.$ext" -type f -exec rm -f {} \;
done
find . -name "*.backup*" -type f -exec rm -f {} \;
find . -name "*before*" -type f -exec rm -f {} \;

# Xóa Python cache (cẩn thận với lệnh này trên Windows)
find . -type d -name "__pycache__" -print0 2>/dev/null | xargs -0 rm -rf 2>/dev/null || true
find . -name "*.pyc" -type f -exec rm -f {} \;
find . -name "*.pyo" -type f -exec rm -f {} \;

# Kiểm tra git status
git status

# Xác nhận KHÔNG có file config/, data/, logs/, backups/, venv/, *.db
# Nếu có, thêm vào .gitignore trước khi tiếp tục
```

## ✅ Xác nhận cuối cùng

Trước khi push lên GitHub Public, xác nhận:

- [ ] Đã xóa tất cả backup files
- [ ] Đã xóa tất cả __pycache__
- [ ] .gitignore bảo vệ config/, data/, logs/, backups/, venv/, *.db
- [ ] Không có hardcoded secrets trong source code
- [ ] Placeholder tokens trong docs rõ ràng (YOUR_PASSWORD, YOUR_TOKEN)
- [ ] Test suite đã viết (chưa chạy được do Windows không có Python)
- [ ] Documentation đã hoàn chỉnh

---

**Ngày kiểm tra**: 2026-11-20  
**Phiên bản**: v8.9.9.65  
**Người rà soát**: Claude Code (Opus 5.5)
