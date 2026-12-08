"""
Valcanum
=======
Aplikasi desktop untuk Windows: mendaftarkan folder pilihan, lalu memilih
aksi terhadap folder tersebut secara terpisah dan bisa diulang-ulang:

- SEMBUNYIKAN  : folder diberi atribut Hidden+System (hilang dari Explorer).
                 Tidak butuh password - sifatnya cuma kerapian tampilan,
                 bisa ditampilkan lagi kapan saja.
- KUNCI        : folder diberi izin NTFS "Deny" untuk user saat ini lewat
                 `icacls`, sehingga folder benar-benar tidak bisa dibuka
                 (Access Denied) sampai dibuka kembali lewat aplikasi ini
                 dengan password master. Ini lebih kuat daripada sekadar
                 menyembunyikan, walau tetap BUKAN enkripsi isi file.
- KUNCI & SEMBUNYIKAN : melakukan keduanya sekaligus.

Kedua aksi ini independen dan reversible - folder tetap ada di "Daftar
Folder" apa pun statusnya, dan bisa dikunci/disembunyikan ulang kapan saja.

Password disimpan sebagai hash (PBKDF2-HMAC-SHA256 + salt), tidak pernah
sebagai teks biasa.
"""

import ctypes
import glob
import hashlib
import json
import asyncio
import os
import shutil
import queue
import re
import secrets
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk
import xml.etree.ElementTree as ET

try:
    import winreg
except ImportError:
    winreg = None

try:
    import win32com.client
    HAS_WIN32COM = True
except ImportError:
    HAS_WIN32COM = False

try:
    import customtkinter as ctk
    HAS_CTK = True
except ImportError:
    HAS_CTK = False

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from argon2.low_level import hash_secret_raw, Type as Argon2Type
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False

try:
    from fido2.hid import CtapHidDevice
    from fido2.client import Fido2Client, DefaultClientDataCollector, UserInteraction
    from fido2.server import Fido2Server
    from fido2.webauthn import PublicKeyCredentialRpEntity, PublicKeyCredentialUserEntity, AttestedCredentialData
    HAS_FIDO2 = True
except ImportError:
    HAS_FIDO2 = False

APP_VERSION = "2.1.0"

# -- font aplikasi: Segoe UI (font sistem bawaan Windows) dipakai konsisten
# di seluruh aplikasi, termasuk tabel ttk.Treeview, supaya tipografinya
# senada dan terlihat lebih profesional (bukan campuran font bawaan
# CustomTkinter dengan font default Tk yang beda).
FONT_FAMILY = "Segoe UI"
APP_DIR = os.path.join(os.path.expanduser("~"), ".valcanum")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
OLD_APP_DIR = os.path.join(os.path.expanduser("~"), ".vaultix")  # folder config versi lama (sebelum berganti nama dari Vaultix)
OLD_CONFIG_PATH = os.path.join(OLD_APP_DIR, "config.json")

# -- palet warna kustom untuk elemen yang butuh styling manual (badge, sidebar, dll) --
# ACCENT/ACCENT_SOFT/SIDEBAR_BG bersifat MUTABLE (diubah oleh apply_color_theme()
# saat tema warna diganti) - kode lain membaca nilainya secara dinamis di setiap
# pemanggilan, jadi cukup diganti sekali di sini lalu rebuild_ui() untuk berlaku.
ACCENT = ("#2C5FBF", "#4C8CFF")          # (light, dark)
ACCENT_SOFT = ("#DCE8FF", "#1B2A4A")     # background lembut untuk highlight/active state
SIDEBAR_BG = None                        # None = pakai warna default CTk
CARD_RADIUS = 14
BADGE_COLORS = {
    # Warna badge status (hijau/kuning/merah) SENGAJA tidak ikut berubah per
    # tema, supaya makna semantiknya (baik/waspada/buruk) tetap konsisten di
    # semua skema warna.
    "green": {"bg": ("#DCFCE7", "#123522"), "fg": ("#15803D", "#4ADE80")},
    "yellow": {"bg": ("#FEF9C3", "#3F3410"), "fg": ("#A16207", "#FDE047")},
    "red": {"bg": ("#FEE2E2", "#3A1414"), "fg": ("#B91C1C", "#F87171")},
}

# -- preset tema warna/skin bernama. "ctk_base" pakai tema bawaan CustomTkinter
# yang sudah teruji (blue/green/dark-blue) sebagai fondasi warna tombol/switch
# bawaan, dipadukan dengan ACCENT/ACCENT_SOFT/SIDEBAR_BG kustom untuk identitas
# visual yang khas per tema. --
THEME_PRESETS = {
    "ocean-blue": {
        "label": "Ocean Blue (Default)",
        "ctk_base": "dark-blue",
        "accent": ("#2C5FBF", "#4C8CFF"),
        "accent_soft": ("#DCE8FF", "#1B2A4A"),
        "sidebar_bg": None,
    },
    "red-moon": {
        "label": "Red Moon",
        "ctk_base": "dark-blue",
        "accent": ("#B91C1C", "#EF4444"),
        "accent_soft": ("#FEE2E2", "#3A1414"),
        "sidebar_bg": ("#F7E9E9", "#160B0B"),
    },
    "emerald-forest": {
        "label": "Emerald Forest",
        "ctk_base": "green",
        "accent": ("#15803D", "#4ADE80"),
        "accent_soft": ("#DCFCE7", "#0F2818"),
        "sidebar_bg": ("#E9F7EC", "#0B1A10"),
    },
    "midnight-violet": {
        "label": "Midnight Violet",
        "ctk_base": "dark-blue",
        "accent": ("#6D28D9", "#A78BFA"),
        "accent_soft": ("#EDE4FF", "#211736"),
        "sidebar_bg": ("#F1ECFB", "#150F22"),
    },
    "sunset-amber": {
        "label": "Sunset Amber",
        "ctk_base": "blue",
        "accent": ("#C2410C", "#FB923C"),
        "accent_soft": ("#FFEAD5", "#3A1F0E"),
        "sidebar_bg": ("#FFF4E7", "#1D1409"),
    },
    "arctic-teal": {
        "label": "Arctic Teal",
        "ctk_base": "green",
        "accent": ("#0F766E", "#2DD4BF"),
        "accent_soft": ("#CCFBF1", "#0C2422"),
        "sidebar_bg": ("#E7FBF8", "#091917"),
    },
}


def apply_color_theme(theme_key: str):
    """Terapkan preset tema warna secara global (memutasi ACCENT/ACCENT_SOFT/
    SIDEBAR_BG module-level). Panggil SEBELUM widget CTk baru dibuat (baik
    saat startup maupun sebelum rebuild_ui()) supaya widget memakai warna
    preset yang benar - CustomTkinter tidak mewarnai ulang widget yang sudah
    ada secara retroaktif."""
    global ACCENT, ACCENT_SOFT, SIDEBAR_BG
    preset = THEME_PRESETS.get(theme_key, THEME_PRESETS["ocean-blue"])
    ACCENT = preset["accent"]
    ACCENT_SOFT = preset["accent_soft"]
    SIDEBAR_BG = preset["sidebar_bg"]
    if HAS_CTK:
        try:
            ctk.set_default_color_theme(preset["ctk_base"])
        except Exception:
            pass

# -- terjemahan UI utama (sidebar, header halaman, tombol aksi, header tabel) --
# Cakupan saat ini: chrome/navigasi utama. Deskripsi panjang & dialog detail
# masih Bahasa Indonesia - bisa ditambah bertahap kalau dibutuhkan.
TRANSLATIONS = {
    "id": {
        "app_tagline": "secure vault manager",
        "vault_active": "VAULT AKTIF",
        "nav_folders": "Folders", "nav_encryption": "Encryption",
        "nav_dashboard": "Dashboard", "nav_activity": "Activity", "nav_settings": "Settings",
        "nav_about": "About",
        "theme_label": "TEMA", "language_label": "BAHASA",
        "btn_add_vault": "+ Vault", "btn_rename_vault": "Ganti Nama",
        "folders_title": "Daftar Folder",
        "btn_select_all": "Pilih Semua", "btn_deselect_all": "Batal Pilih Semua",
        "btn_add_folder": "+ Tambah Folder", "btn_remove_folder": "Hapus dari Daftar",
        "col_folder": "Folder", "col_display_status": "Status Tampilan",
        "col_lock_status": "Status Kunci", "col_encryption_status": "Status Enkripsi",
        "section_hide": "👁  Sembunyikan (tanpa password)",
        "btn_hide": "Sembunyikan", "btn_show": "Tampilkan",
        "section_lock": "🔒  Kunci (butuh password)",
        "btn_lock": "Kunci", "btn_unlock": "Buka Kunci",
        "section_combo": "⚡  Gabungan (butuh password)",
        "btn_lock_hide": "Kunci & Sembunyikan", "btn_unlock_show": "Buka Kunci & Tampilkan",
        "encryption_title": "🔐 Encryption",
        "dashboard_title": "Security Status",
        "activity_title": "🛡 Activity",
        "settings_title": "⚙ Settings",
        "btn_refresh": "↻ Refresh", "btn_save": "Simpan", "btn_cancel": "Batal", "btn_ok": "OK",

        # -- Settings --
        "settings_active_vault": "Vault aktif: {name}",
        "theme_skin_title": "Color Theme / Skin",
        "theme_skin_desc": "Ganti skema warna aplikasi (aksen, sidebar, tombol). Diterapkan langsung.",
        "password_master_title": "Password Master",
        "password_master_desc": "Ganti password master yang dipakai untuk semua verifikasi.",
        "btn_change_password": "Ganti Password",
        "pin_title": "PIN",
        "pin_desc": "Atur PIN 4-8 digit sebagai alternatif password master untuk verifikasi cepat.",
        "btn_setup_pin": "Atur PIN",
        "recovery_key_title": "Recovery Key",
        "recovery_key_desc_created": "Dibuat: {date}. Bisa dipakai untuk reset password login vault kalau lupa (tidak bisa membuka file yang sudah dienkripsi dengan password lama).",
        "recovery_key_desc_not_created": "Belum dibuat. Sangat disarankan dibuat SEKARANG selagi masih ingat password - tidak bisa dibuat lagi setelah lupa password.",
        "btn_recreate": "Buat Ulang", "btn_create_now": "Buat Sekarang",
        "decoy_banner_title": "🎭 Anda sedang berada di dalam Decoy Vault",
        "decoy_banner_desc": "ini tampilan alternatif yang muncul karena password decoy dimasukkan. Untuk kembali ke vault asli, pilih vault ini lagi di dropdown lalu masukkan password aslinya.",
        "decoy_title": "Decoy Vault",
        "decoy_active_desc": "Aktif untuk vault ini - password berbeda saat membuka vault ini akan menampilkan folder yang berbeda pula.",
        "btn_manage": "Kelola",
        "decoy_inactive_desc": "Belum diaktifkan. Kalau diaktifkan, password ALTERNATIF yang Anda tentukan akan menampilkan folder 'biasa saja' yang berbeda dari folder asli - untuk kondisi terpaksa (mis. diminta buka vault di depan orang lain). BUKAN perlindungan level forensik - baca penjelasan sebelum mengaktifkan.",
        "btn_activate": "Aktifkan",
        "security_key_title": "Security Key (FIDO2) — BETA",
        "security_key_registered_desc": "Terdaftar (BETA). Bisa dipakai sebagai alternatif verifikasi - sentuh kunci fisik saat diminta.",
        "security_key_not_registered_desc": "Belum didaftarkan. FITUR BETA: pakai kunci keamanan fisik FIDO2 (mis. YubiKey) sebagai alternatif verifikasi - komunikasi langsung ke USB, bukan lewat WinRT (beda dari Windows Hello), tapi belum diuji menyeluruh di berbagai merek kunci.",
        "btn_unregister": "Lepas Pendaftaran", "btn_register_key": "Daftarkan Kunci",
        "security_key_not_installed_desc": "Package 'fido2' belum terinstall. Jalankan: pip install fido2, lalu buka lagi Valcanum.",
        "btn_info": "Info",
        "windows_hello_title": "Windows Hello (PIN Hello / Fingerprint / Face) — Belum Siap",
        "windows_hello_desc": "Sementara dinonaktifkan: API Windows Hello yang tersedia untuk aplikasi desktop klasik seperti Valcanum ternyata butuh implementasi tingkat rendah yang lebih rumit & berisiko untuk dipasang dengan aman saat ini. Gunakan Password atau PIN untuk sementara - fitur ini akan diaktifkan lagi kalau sudah ada solusi yang teruji aman.",
        "access_history_title": "Riwayat Akses Folder",
        "access_history_desc": "Lihat folder/file yang baru-baru ini dibuka di perangkat ini (mode ringan & audit log lengkap).",
        "btn_open": "Buka",
        "auto_lock_title": "Auto Lock", "btn_configure": "Konfigurasi",
        "screenshot_protection_title": "Screenshot & Screen-Recording Protection",
        "screenshot_protection_desc": "Mencegah jendela Valcanum (daftar folder, Recovery Key, dialog password, dll) tertangkap di screenshot/perekaman layar/remote desktop - tampil hitam/kosong di hasil tangkapan, tetap normal di layar Anda. HANYA melindungi jendela Valcanum sendiri, TIDAK melindungi isi folder asli di File Explorer. Butuh Windows 10 versi 2004 ke atas; berlaku untuk jendela baru yang dibuka setelah diaktifkan.",
        "clipboard_protection_title": "Clipboard Protection",
        "clipboard_protection_desc": "Data sensitif yang disalin (mis. Recovery Key) otomatis dibersihkan dari clipboard setelah {seconds} detik, dan dikecualikan dari Clipboard History (Win+V) & Cloud Clipboard Windows.",
        "delete_vault_title": "Hapus Vault Ini",
        "delete_vault_desc": "Hapus vault '{name}' dari daftar Valcanum (folder aslinya tidak akan dihapus, hanya dilepas dari pengelolaan aplikasi). Tidak bisa dilakukan kalau ini vault terakhir.",
        "btn_delete_vault": "Hapus Vault",

        # -- Dashboard --
        "dashboard_folder_section": "📁 Folder",
        "dashboard_folder_summary": "{locked} dari {total} folder terkunci · {hidden} dari {total} tersembunyi",
        "dashboard_no_folders": "Belum ada folder di daftar.",

        # -- Encryption --
        "encryption_intro": "Berbeda dari mode Sembunyikan/Kunci (yang hanya mengubah atribut/izin, TIDAK menyentuh isi file) - mode ini benar-benar MENGENKRIPSI ISI setiap file di dalam folder terpilih pakai AES-256-GCM, kunci diturunkan dari password Anda lewat Argon2id. Walaupun hard disk/SSD diambil dan dibaca langsung (bypass Windows sepenuhnya), isinya tetap acak tanpa password yang benar.",
        "encryption_warning": "⚠ PENTING: tidak ada mekanisme 'lupa password' untuk data terenkripsi. Kalau password vault ini hilang, file yang terenkripsi TIDAK BISA dipulihkan oleh siapa pun, termasuk Anda sendiri. File yang sedang terkunci (NTFS) harus dibuka kuncinya dulu sebelum bisa dienkripsi/didekripsi.",
        "encryption_no_folders": "Belum ada folder di daftar (tambahkan dulu di halaman Folders).",
        "encryption_hint": "Centang folder yang mau diproses (tercentang di sini otomatis tercentang juga di halaman Folders, dan sebaliknya).",
        "btn_encrypt_selected": "Enkripsi Folder Tercentang",
        "btn_decrypt_selected": "Dekripsi Folder Tercentang",
        "encryption_not_installed": "Fitur ini butuh package tambahan yang belum terinstall:\npip install cryptography argon2-cffi\n\nInstall dulu lalu buka lagi Valcanum.",

        # -- Activity --
        "activity_desc": "Catatan kejadian keamanan Valcanum: password diverifikasi/salah,\nfolder dikunci/dibuka, dan aksi lainnya. Disimpan lokal di perangkat ini.",
        "btn_clear_log": "Bersihkan Log",
        "activity_col_time": "Waktu", "activity_col_event": "Kejadian",
        "activity_clear_confirm": "Hapus seluruh riwayat aktivitas keamanan?",

        # -- Pesan umum --
        "msg_success": "Sukses", "msg_info": "Info", "msg_confirm": "Konfirmasi", "msg_error": "Error",

        # -- Dialog PIN --
        "pin_verify_title": "Verifikasi Password Master",
        "pin_dialog_title": "Atur PIN — {name}",
        "pin_status": "Status PIN saat ini: {status}",
        "pin_status_active": "Aktif", "pin_status_inactive": "Nonaktif",
        "pin_dialog_desc": "PIN adalah alternatif password yang lebih pendek (4-8 digit\nangka) untuk verifikasi cepat kunci/buka kunci folder.",
        "pin_placeholder_new": "PIN baru (4-8 digit angka)",
        "pin_placeholder_repeat": "Ulangi PIN baru",
        "pin_err_format": "PIN harus berupa angka, panjang 4-8 digit.",
        "pin_err_mismatch": "PIN tidak cocok, coba lagi.",
        "pin_saved": "PIN berhasil disimpan.",
        "pin_not_active": "PIN memang belum aktif.",
        "pin_disable_confirm": "Nonaktifkan PIN? Anda hanya bisa memakai password master setelah ini.",
        "pin_disabled": "PIN dinonaktifkan.",
        "btn_save_pin": "Simpan PIN", "btn_disable_pin": "Nonaktifkan PIN",

        # -- Dialog Auto Lock --
        "al_dialog_title": "Konfigurasi Auto Lock — {name}",
        "al_intro": "Kunci & sembunyikan ulang otomatis semua folder yang sedang\nterbuka di vault ini, kalau kondisi berikut terpenuhi:",
        "al_idle_label": "Tidak ada aktivitas selama:", "al_minutes_unit": "menit",
        "al_trig_inactive": "Tidak ada aktivitas (idle) selama durasi di atas",
        "al_trig_lock": "Komputer dikunci (Windows Lock)",
        "al_trig_focus": "Aplikasi Valcanum kehilangan fokus",
        "al_note": "Catatan: \"Komputer dikunci\" dideteksi lewat polling ringan (cek jendela lock-screen tiap 5 detik) - aman, tidak menyentuh message loop Windows. \"Sleep\" dan \"User logout\" belum tersedia: cara deteksi paling aman untuk keduanya butuh integrasi lebih dalam yang belum siap kami pasang tanpa risiko crash.",
        "al_err_minutes": "Durasi harus angka bulat minimal 1 menit.",
        "al_lbl_inactive": "tidak aktif", "al_lbl_lock": "komputer dikunci", "al_lbl_sleep": "komputer sleep",
        "al_lbl_logout": "logout", "al_lbl_focus": "aplikasi kehilangan fokus",
        "al_desc_on": "Aktif — {minutes} menit tidak aktif. Pemicu: {triggers}",
        "al_none_selected": "(belum ada dipilih)",
        "al_desc_off": "Nonaktif — folder yang sedang terbuka tidak akan dikunci otomatis.",

        # -- Dialog Clipboard Protection --
        "cb_dialog_title": "Konfigurasi Clipboard Protection",
        "cb_prompt": "Berapa detik sebelum clipboard dibersihkan otomatis\nsetelah menyalin data sensitif (mis. Recovery Key)?",
        "cb_seconds_unit": "detik",
        "cb_err": "Masukkan angka bulat minimal 5 detik.",

        # -- Dialog Vault --
        "vault_new_title": "Vault Baru",
        "vault_name_new_label": "Nama vault baru:",
        "vault_name_placeholder": "Contoh: Kerja, Pribadi, Proyek",
        "vault_err_empty": "Nama vault tidak boleh kosong.",
        "vault_pw_title": "Buat Password untuk Vault '{name}'",
        "vault_pw_prompt": "Buat password master untuk vault ini (minimal 4 karakter):",
        "btn_create_vault": "Buat Vault",
        "vault_rename_title": "Ganti Nama Vault",
        "vault_name_label": "Nama vault:",

        # -- Dialog password bersama --
        "pw_placeholder": "Password", "pw_placeholder_repeat": "Ulangi password",
        "pw_err_empty": "Password tidak boleh kosong.",
        "pw_err_short": "Password minimal 4 karakter.",
        "pw_err_mismatch": "Password tidak cocok, coba lagi.",
        "pw_forgot_link": "Lupa password? Gunakan Recovery Key",

        # -- Recovery Key --
        "rk_regen_verify": "Verifikasi untuk Membuat Ulang Recovery Key '{name}'",
        "rk_regen_confirm": "Vault ini sudah punya recovery key. Membuat yang baru akan membuat recovery key LAMA tidak berlaku lagi. Lanjutkan?",
        "rk_dialog_title": "Recovery Key Anda",
        "rk_heading": "Recovery Key untuk vault '{name}'",
        "rk_save_warning": "Simpan ini di tempat AMAN (password manager, kertas, dsb). Hanya ditampilkan SEKALI - kalau tertutup, tidak bisa dilihat lagi (harus buat baru, yang lama otomatis tidak berlaku).",
        "rk_scope_warning": "⚠ Recovery key ini HANYA untuk reset password login vault (buka kunci NTFS, PIN, dll). TIDAK BISA membuka file yang sudah dienkripsi lewat Mode Encryption dengan password lama - untuk itu, password aslinya wajib diingat/disimpan terpisah.",
        "rk_copied_title": "Disalin",
        "rk_copied": "Recovery key disalin. Clipboard akan otomatis dibersihkan dalam {seconds} detik.",
        "rk_email_subject": "Valcanum Recovery Key - {name}",
        "rk_email_body": "Recovery Key untuk vault '{name}' di Valcanum:\n\n{key}\n\nSimpan email ini di tempat aman. Recovery key ini hanya bisa dipakai untuk reset password login vault, bukan untuk membuka file yang sudah dienkripsi lewat Mode Encryption.",
        "btn_copy": "Salin", "btn_send_email": "Kirim ke Email", "btn_saved_it": "Saya Sudah Menyimpannya",
        "rk_flow_none": "Vault '{name}' belum punya recovery key. Buat dulu lewat halaman Settings SEBELUM lupa password (tidak bisa dibuat sekarang kalau sedang tidak bisa login).",
        "rk_flow_title": "Lupa Password - Masukkan Recovery Key",
        "rk_flow_prompt": "Masukkan recovery key untuk vault '{name}':",
        "rk_flow_wrong": "Recovery key salah.",
        "rk_flow_ok_title": "Recovery Key Benar",
        "rk_flow_ok": "Recovery key benar. Anda akan diminta membuat password master BARU.\n\nPENTING: kalau vault ini sebelumnya punya folder yang dienkripsi lewat Mode Encryption dengan password LAMA, folder itu TIDAK akan bisa didekripsi dengan password baru - password lama tetap wajib diingat khusus untuk itu.",
        "rk_flow_newpw_title": "Buat Password Baru",
        "rk_flow_newpw_prompt": "Buat password master baru (minimal 4 karakter):",
        "rk_flow_done": "Password master berhasil direset.",

        # -- Prompt verifikasi umum --
        "verify_vault_title": "Verifikasi Password Vault '{name}'",
        "verify_default_title": "Verifikasi Password",
        "master_pw_prompt": "Masukkan password master vault '{name}':",
        "master_pw_or_pin": "\n(atau PIN Anda)",
        "wrong_pw_or_pin": "Password/PIN salah.",
        "wrong_password": "Password salah.",
        "msg_failed": "Gagal",
        "enc_pw_prompt": "Masukkan password master penuh vault '{name}'\n(wajib password, bukan PIN - dipakai langsung sebagai bahan kunci enkripsi):",
        "hello_ask": "Verifikasi vault '{name}' dengan Windows Hello (PIN Hello/sidik jari/wajah - sesuai yang terdaftar di perangkat)?\n\nPilih \"No\" untuk pakai password/PIN biasa.",
        "hello_prompt": "Verifikasi untuk membuka vault '{name}' di Valcanum",
        "hello_failed": "Verifikasi Windows Hello gagal:\n\n{detail}",
        "sk_verify_ask": "Verifikasi vault '{name}' dengan Security Key (FIDO2, BETA)?\n\nPilih \"No\" untuk pakai password/PIN biasa.",
        "sk_verify_title": "Verifikasi Security Key",
        "sk_touch": "Sentuh kunci keamanan Anda sekarang...",
        "sk_verify_failed": "Verifikasi Security Key gagal:\n\n{detail}",

        # -- Decoy Vault --
        "decoy_setup_title": "Aktifkan Decoy Vault?",
        "decoy_setup_confirm": "Decoy Vault membuat vault tersembunyi kedua yang hanya muncul kalau password DECOY dimasukkan saat membuka vault ini - password asli tetap menampilkan vault asli seperti biasa.\n\nPENTING: ini BUKAN perlindungan level forensik. Kalau file config.json Valcanum diperiksa langsung oleh yang paham strukturnya, keberadaan decoy vault masih bisa terlihat. Fitur ini untuk skenario 'diminta buka vault di depan orang lain', bukan untuk menghindari analisis forensik mendalam.\n\nLanjutkan?",
        "decoy_pw_title": "Buat Password Decoy",
        "decoy_pw_prompt": "Buat password DECOY untuk vault '{name}'\n(harus BEDA dari password asli, minimal 4 karakter):",
        "decoy_err_same": "Password decoy tidak boleh sama dengan password asli.",
        "decoy_created": "Decoy Vault berhasil dibuat. Sekarang isi dengan folder 'biasa saja': pilih vault ini lagi dari dropdown, masukkan password DECOY (bukan password asli), lalu tambahkan folder seperti biasa.",
        "decoy_none": "Vault ini tidak punya Decoy Vault aktif.",
        "decoy_manage_title": "Kelola Decoy Vault",
        "decoy_manage_head": "Decoy Vault aktif untuk vault ini.",
        "decoy_manage_desc": "Untuk mengisi/mengecek folder di dalamnya: pilih vault ini lagi dari dropdown lalu masukkan password decoy (bukan password asli).",
        "decoy_change_title": "Ganti Password Decoy",
        "decoy_change_prompt": "Buat password decoy baru (minimal 4 karakter):",
        "decoy_pw_changed": "Password decoy berhasil diganti.",
        "decoy_remove_confirm": "Nonaktifkan & hapus Decoy Vault ini? Folder yang ada di dalamnya akan ikut terhapus dari daftar Valcanum (folder aslinya di disk TIDAK dihapus).",
        "btn_change_decoy_pw": "Ganti Password Decoy", "btn_delete_decoy": "Hapus Decoy Vault",
        "enter_vault_title": "Buka Vault '{name}'",
        "enter_vault_prompt": "Masukkan password untuk vault '{name}':",

        # -- Security Key --
        "sk_not_installed_msg": "Package 'fido2' belum terinstall.\n\npip install fido2",
        "sk_register_title": "Daftarkan Security Key? (BETA)",
        "sk_register_confirm": "Colokkan kunci keamanan FIDO2 (mis. YubiKey) ke port USB SEKARANG, lalu klik Yes. Anda akan diminta menyentuh tombol fisik di kunci itu begitu proses dimulai.\n\nFitur ini masih BETA - kalau gagal, vault tetap aman dipakai lewat password/PIN seperti biasa.",
        "sk_registering_title": "Mendaftarkan Security Key",
        "sk_registered_ok": "Security Key berhasil didaftarkan.",
        "sk_remove_confirm": "Lepas pendaftaran Security Key dari vault ini?",
        "sk_removed": "Security Key dilepas.",

        # -- Aksi folder: status, progres, pesan --
        "st_hidden": "🙈 Tersembunyi", "st_visible": "👁 Terlihat",
        "st_locked": "🔒 Terkunci", "st_unlocked": "🔓 Terbuka",
        "st_encrypted": "🔐 Terenkripsi", "st_not_encrypted": "— Tidak Terenkripsi",
        "prog_hiding": "Menyembunyikan Folder...", "prog_showing": "Menampilkan Folder...",
        "prog_locking": "Mengunci Folder...", "prog_unlocking": "Membuka Kunci Folder...",
        "prog_lockhide": "Mengunci & Menyembunyikan...", "prog_unlockshow": "Membuka Semua...",
        "prog_encrypting": "Mengenkripsi Folder (AES-256-GCM)...", "prog_decrypting": "Mendekripsi Folder...",
        "pwt_lock": "Konfirmasi Password untuk Mengunci",
        "pwt_unlock": "Konfirmasi Password untuk Membuka Kunci",
        "pwt_lockhide": "Konfirmasi Password untuk Mengunci & Menyembunyikan",
        "pwt_unlockshow": "Konfirmasi Password untuk Membuka Semua",
        "pwt_encrypt": "Password untuk Mengenkripsi", "pwt_decrypt": "Password untuk Mendekripsi",
        "v_ok_status": "berhasil diubah statusnya", "v_fail_changed": "diubah",
        "v_ok_lockstatus": "berhasil diubah status kuncinya",
        "v_ok_lockhide": "berhasil dikunci & disembunyikan", "v_fail_processed": "diproses",
        "v_ok_unlockshow": "berhasil dibuka semua", "v_fail_opened": "dibuka",
        "v_ok_encrypted": "berhasil dienkripsi", "v_fail_encrypted": "dienkripsi",
        "v_ok_decrypted": "berhasil didekripsi", "v_fail_decrypted": "didekripsi",
        "res_ok": "{n} folder {verb}.",
        "res_fail": "{n} folder GAGAL {verb}:",
        "res_title_partial": "Selesai (sebagian gagal)",
        "m_select_first": "Centang satu atau beberapa folder di daftar terlebih dahulu.",
        "m_same_visibility": "Semua folder terpilih sudah dalam status tampilan yang diminta.",
        "m_same_lock": "Semua folder terpilih sudah dalam status kunci yang diminta.",
        "m_locked_first": "Folder berikut masih terkunci (NTFS) - buka kunci dulu sebelum dienkripsi:\n",
        "m_skipped_encrypted": "{n} folder dilewati (sudah terenkripsi):\n",
        "m_none_encrypted": "Tidak ada folder terenkripsi di antara yang dicentang.",
        "enc_fail": "{failed} dari {total} file gagal dienkripsi (folder mungkin sebagian terenkripsi, cek manual)",
        "dec_fail": "{failed} dari {total} file gagal didekripsi (kemungkinan password salah, atau file rusak/diotak-atik)",
        "m_remove_blocked": "Folder berikut masih tersembunyi/terkunci/terenkripsi, kembalikan dulu ke status normal sebelum dihapus dari daftar:\n",
        "m_remove_confirm": "Hapus folder terpilih dari daftar? (folder itu sendiri tidak akan dihapus)",
        "add_dialog_title": "Pilih folder yang ingin ditambahkan",
        "m_dup_same": "Folder ini sudah ada di daftar vault ini.",
        "m_dup_other": "Folder ini sudah terdaftar di vault '{name}'.\n\nSatu folder hanya boleh ada di satu vault - karena kunci/sembunyikan bekerja di level folder fisik, mendaftarkan folder yang sama di dua vault akan membuat status kuncinya selalu ikut-ikutan (buka di satu vault otomatis membuka juga di vault lain).",
        "dup_title": "Folder Terdaftar di Lebih dari Satu Vault",
        "dup_line": "- {path} (di vault: {vaults})",
        "dup_body": "Ditemukan folder yang terdaftar di lebih dari satu vault (dari sebelum validasi ini aktif). Status kunci/sembunyikan folder ini akan selalu 'ikut-ikutan' di semua vault yang memilikinya, karena secara fisik itu folder yang sama.\n\n",
        "dup_suggest": "\n\nSarannya: buka status folder ini (buka kunci & tampilkan) lalu hapus dari daftar salah satu vault, sisakan hanya di satu vault saja.",

        # -- Dashboard (nilai status) --
        "dash_str_strong": "Kuat", "dash_str_medium": "Sedang", "dash_str_weak": "Lemah", "dash_str_unknown": "Tidak diketahui",
        "dash_enc_active": "AES-256-GCM ({n} dari {total} folder)",
        "dash_enc_none": "Belum ada folder yang dienkripsi",
        "dash_enc_note": "Enkripsi AES-256-GCM tersedia di halaman '🔐 Encryption' - terpisah dari mode Sembunyikan/Kunci.",
        "dash_al_minutes": "{minutes} menit", "dash_off": "Nonaktif", "dash_on": "Aktif",

        # -- First run --
        "welcome_title": "Selamat datang",
        "welcome_body": "Ini adalah pertama kali Anda menjalankan Valcanum.\nSilakan buat password master terlebih dahulu.",
        "firstpw_title": "Buat Password Master",
        "firstpw_prompt": "Buat password master (minimal 4 karakter):",
        "firstpw_done": "Password master berhasil dibuat.",
        "rk_offer_title": "Buat Recovery Key?",
        "rk_offer_body": "Disarankan: buat Recovery Key sekarang untuk jaga-jaga kalau lupa password nanti. Hanya bisa dibuat kalau Anda masih ingat password (tidak bisa dibuat setelah lupa). Buat sekarang?",

        # -- About --
        "about_version": "Versi {v}",
        "about_desc": "Aplikasi desktop untuk melindungi folder pribadi Anda: sembunyikan,\nkunci, dan enkripsi sungguhan (AES-256-GCM), dengan multi-vault,\nauto-lock, decoy vault, dan banyak fitur keamanan lainnya.",
        "about_built": "Dibangun dengan Python, CustomTkinter, cryptography, argon2-cffi, dan fido2.",
        "about_formerly": "Sebelumnya bernama Vaultix.",

        # -- Dialog progres --
        "prog_status0": "Memproses 0 dari {n} folder...",
        "prog_status": "Memproses {i} dari {n}:\n{path}",
        "prog_wait": "Folder besar bisa memakan waktu beberapa saat, mohon tunggu.",

        # -- Riwayat Akses Folder --
        "ah_title": "Riwayat Akses Folder",
        "ah_tab_light": "Riwayat Ringan (Bawaan Windows)", "ah_tab_full": "Riwayat Lengkap (Audit Log)",
        "ah_light_desc": "Menampilkan folder/file yang baru-baru ini dibuka, berdasarkan data\nyang sudah dicatat Windows sendiri (Recent Items & registry MRU).\nRingan (tanpa admin, tanpa setup), tapi TIDAK mencakup akses lewat\nCommand Prompt/PowerShell atau aplikasi non-Explorer, dan tidak\nmencatat siapa/proses apa yang mengakses.",
        "ah_col_name": "Nama", "ah_col_path": "Lokasi", "ah_col_type": "Tipe", "ah_col_source": "Sumber",
        "ah_win_only": "Fitur ini hanya berfungsi di Windows.",
        "ah_no_pywin32": "Catatan: modul 'pywin32' belum terinstall, 'Recent Items' tidak bisa dibaca (jalankan: pip install pywin32). Data registry MRU tetap tampil.",
        "ah_none_found": " Belum ada riwayat yang ditemukan.",
        "ah_full_warn": "Mode ini mencatat SETIAP percobaan akses (baca/tulis/hapus, berhasil\natau ditolak) ke folder yang Anda aktifkan auditnya - termasuk lewat\nCommand Prompt/PowerShell/aplikasi apa pun. Butuh Administrator, harus\ndiaktifkan manual per folder, dan bisa menghasilkan banyak entri log\nkalau folder sering diakses.",
        "ah_not_admin": "\n\n⚠ Aplikasi TIDAK sedang berjalan sebagai Administrator - fitur di tab ini tidak akan berfungsi. Tutup aplikasi, klik kanan main.py/Valcanum.exe, pilih \"Run as administrator\".",
        "ah_need_admin_title": "Butuh Administrator",
        "ah_need_admin": "Jalankan Valcanum sebagai Administrator dulu.",
        "ah_policy_fail": "Tidak bisa mengaktifkan kebijakan audit:\n{err}",
        "ah_v_ok_on": "berhasil diaktifkan auditnya", "ah_v_fail_on": "diaktifkan",
        "ah_v_ok_off": "berhasil dinonaktifkan auditnya", "ah_v_fail_off": "dinonaktifkan",
        "btn_audit_on": "Aktifkan Audit untuk Folder Tercentang",
        "btn_audit_off": "Nonaktifkan Audit untuk Folder Tercentang",
        "ah_col_user": "User", "ah_col_pathfile": "Folder/File", "ah_col_access": "Jenis Akses",
        "ah_col_process": "Proses", "ah_col_result": "Hasil",
        "ah_status_initial": "Klik \"Refresh Log Audit\" untuk memuat data (hanya menampilkan folder yang sudah diaktifkan auditnya).",
        "ah_status_need_admin": "Butuh Administrator untuk membaca Security Event Log.",
        "ah_status_read_fail": "Gagal membaca log: {err}",
        "ah_status_shown": "Menampilkan {n} kejadian (dari folder yang sudah diaktifkan auditnya).",
        "btn_refresh_audit": "Refresh Log Audit",

        # -- Pesan dari fungsi backend --
        "fb_fido_missing": "Package 'fido2' belum terinstall. Jalankan: pip install fido2",
        "fb_fido_missing_short": "Package 'fido2' belum terinstall.",
        "fb_fido_nodevice": "Tidak ada kunci keamanan FIDO2 terdeteksi. Pastikan sudah dicolok ke port USB.",
        "fb_fido_register_fail": "Gagal registrasi kunci keamanan: {err}",
        "fb_verified": "Berhasil diverifikasi.",
        "fb_fido_verify_fail": "Verifikasi gagal (kunci keamanan mungkin tidak cocok, atau tidak disentuh tepat waktu): {err}",
        "fb_audit_read_fail": "Gagal membaca Security Event Log",
        "fb_audit_need_admin": "\n\nPastikan aplikasi dijalankan sebagai Administrator.",
        "fb_no_response": "Tidak ada respons.",
        "fb_not_encrypted_file": "Bukan file terenkripsi Valcanum: {path}",
        "fb_bad_filename": "Nama file tidak sesuai format Valcanum: {path}",
        "cp_old_title": "Verifikasi Password Lama",
        "cp_new_title": "Password Baru",
        "cp_new_prompt": "Masukkan password master baru (minimal 4 karakter):",
        "cp_done": "Password master berhasil diganti.",

        # -- Hapus Vault --
        "dv_last": "Tidak bisa menghapus vault terakhir - minimal harus ada 1 vault.",
        "dv_decoy_warn": "\n\nVault ini punya Decoy Vault tertaut - decoy-nya akan ikut terhapus.",
        "dv_confirm": "Hapus vault '{name}' dari daftar Valcanum?\n\nFolder yang masih dalam status tersembunyi/terkunci di vault ini TIDAK akan otomatis dibuka - pastikan sudah dibuka dulu sebelum menghapus vault.",
    },
    "en": {
        "app_tagline": "secure vault manager",
        "vault_active": "ACTIVE VAULT",
        "nav_folders": "Folders", "nav_encryption": "Encryption",
        "nav_dashboard": "Dashboard", "nav_activity": "Activity", "nav_settings": "Settings",
        "nav_about": "About",
        "theme_label": "THEME", "language_label": "LANGUAGE",
        "btn_add_vault": "+ Vault", "btn_rename_vault": "Rename",
        "folders_title": "Folder List",
        "btn_select_all": "Select All", "btn_deselect_all": "Deselect All",
        "btn_add_folder": "+ Add Folder", "btn_remove_folder": "Remove from List",
        "col_folder": "Folder", "col_display_status": "Visibility",
        "col_lock_status": "Lock Status", "col_encryption_status": "Encryption Status",
        "section_hide": "👁  Hide (no password)",
        "btn_hide": "Hide", "btn_show": "Show",
        "section_lock": "🔒  Lock (password required)",
        "btn_lock": "Lock", "btn_unlock": "Unlock",
        "section_combo": "⚡  Combined (password required)",
        "btn_lock_hide": "Lock & Hide", "btn_unlock_show": "Unlock & Show",
        "encryption_title": "🔐 Encryption",
        "dashboard_title": "Security Status",
        "activity_title": "🛡 Activity",
        "settings_title": "⚙ Settings",
        "btn_refresh": "↻ Refresh", "btn_save": "Save", "btn_cancel": "Cancel", "btn_ok": "OK",

        # -- Settings --
        "settings_active_vault": "Active vault: {name}",
        "theme_skin_title": "Color Theme / Skin",
        "theme_skin_desc": "Change the app's color scheme (accent, sidebar, buttons). Applied instantly.",
        "password_master_title": "Master Password",
        "password_master_desc": "Change the master password used for all verification.",
        "btn_change_password": "Change Password",
        "pin_title": "PIN",
        "pin_desc": "Set a 4-8 digit PIN as an alternative to the master password for quick verification.",
        "btn_setup_pin": "Set Up PIN",
        "recovery_key_title": "Recovery Key",
        "recovery_key_desc_created": "Created: {date}. Can be used to reset the vault login password if forgotten (cannot open files already encrypted with the old password).",
        "recovery_key_desc_not_created": "Not created yet. Strongly recommended to create it NOW while you still remember your password - it can't be created after you've forgotten it.",
        "btn_recreate": "Recreate", "btn_create_now": "Create Now",
        "decoy_banner_title": "🎭 You are currently inside the Decoy Vault",
        "decoy_banner_desc": "This is the alternate view shown because the decoy password was entered. To return to the real vault, select this vault again from the dropdown and enter the real password.",
        "decoy_title": "Decoy Vault",
        "decoy_active_desc": "Active for this vault - a different password when opening this vault will show different folders.",
        "btn_manage": "Manage",
        "decoy_inactive_desc": "Not activated yet. Once activated, an ALTERNATE password you set will show 'ordinary' folders different from the real ones - useful for duress situations (e.g. asked to open the vault in front of others). NOT forensic-level protection - read the explanation before enabling.",
        "btn_activate": "Activate",
        "security_key_title": "Security Key (FIDO2) — BETA",
        "security_key_registered_desc": "Registered (BETA). Can be used as an alternative verification method - touch the physical key when prompted.",
        "security_key_not_registered_desc": "Not registered yet. BETA FEATURE: use a physical FIDO2 security key (e.g. YubiKey) as an alternative verification method - communicates directly over USB, not via WinRT (unlike Windows Hello), but hasn't been thoroughly tested across different key brands.",
        "btn_unregister": "Unregister", "btn_register_key": "Register Key",
        "security_key_not_installed_desc": "The 'fido2' package isn't installed yet. Run: pip install fido2, then reopen Valcanum.",
        "btn_info": "Info",
        "windows_hello_title": "Windows Hello (PIN Hello / Fingerprint / Face) — Not Ready",
        "windows_hello_desc": "Temporarily disabled: the Windows Hello API available to classic desktop apps like Valcanum turned out to require more complex and risky low-level implementation to install safely right now. Use Password or PIN for now - this feature will be re-enabled once a tested, safe solution is available.",
        "access_history_title": "Folder Access History",
        "access_history_desc": "View files/folders recently opened on this device (lightweight mode & full audit log).",
        "btn_open": "Open",
        "auto_lock_title": "Auto Lock", "btn_configure": "Configure",
        "screenshot_protection_title": "Screenshot & Screen-Recording Protection",
        "screenshot_protection_desc": "Prevents Valcanum's windows (folder list, Recovery Key, password dialogs, etc.) from being captured in screenshots/screen recordings/remote desktop - they appear black/blank in captures, but stay normal on your own screen. ONLY protects Valcanum's own windows, does NOT protect actual folder contents in File Explorer. Requires Windows 10 version 2004 or later; applies to new windows opened after enabling.",
        "clipboard_protection_title": "Clipboard Protection",
        "clipboard_protection_desc": "Sensitive data copied (e.g. Recovery Key) is automatically cleared from the clipboard after {seconds} seconds, and excluded from Windows Clipboard History (Win+V) & Cloud Clipboard.",
        "delete_vault_title": "Delete This Vault",
        "delete_vault_desc": "Remove vault '{name}' from Valcanum's list (the actual folder won't be deleted, just unmanaged by the app). Can't be done if this is the last vault.",
        "btn_delete_vault": "Delete Vault",

        # -- Dashboard --
        "dashboard_folder_section": "📁 Folders",
        "dashboard_folder_summary": "{locked} of {total} folders locked · {hidden} of {total} hidden",
        "dashboard_no_folders": "No folders in the list yet.",

        # -- Encryption --
        "encryption_intro": "Unlike Hide/Lock mode (which only changes attributes/permissions, does NOT touch file contents) - this mode actually ENCRYPTS THE CONTENTS of every file in the selected folder using AES-256-GCM, with the key derived from your password via Argon2id. Even if the hard disk/SSD is removed and read directly (bypassing Windows entirely), the contents stay scrambled without the correct password.",
        "encryption_warning": "⚠ IMPORTANT: there's no 'forgot password' mechanism for encrypted data. If this vault's password is lost, the encrypted files CANNOT be recovered by anyone, including you. Folders currently NTFS-locked must be unlocked first before they can be encrypted/decrypted.",
        "encryption_no_folders": "No folders in the list yet (add some on the Folders page first).",
        "encryption_hint": "Check the folders you want to process (checking here also checks them on the Folders page, and vice versa).",
        "btn_encrypt_selected": "Encrypt Checked Folders",
        "btn_decrypt_selected": "Decrypt Checked Folders",
        "encryption_not_installed": "This feature needs additional packages that aren't installed yet:\npip install cryptography argon2-cffi\n\nInstall them, then reopen Valcanum.",

        # -- Activity --
        "activity_desc": "Log of Valcanum security events: password verified/incorrect,\nfolders locked/unlocked, and other actions. Stored locally on this device.",
        "btn_clear_log": "Clear Log",
        "activity_col_time": "Time", "activity_col_event": "Event",
        "activity_clear_confirm": "Delete all security activity history?",

        # -- Common messages --
        "msg_success": "Success", "msg_info": "Info", "msg_confirm": "Confirm", "msg_error": "Error",

        # -- PIN dialog --
        "pin_verify_title": "Verify Master Password",
        "pin_dialog_title": "Set PIN — {name}",
        "pin_status": "Current PIN status: {status}",
        "pin_status_active": "Active", "pin_status_inactive": "Inactive",
        "pin_dialog_desc": "A PIN is a shorter alternative to the password (4-8 digits)\nfor quick verification when locking/unlocking folders.",
        "pin_placeholder_new": "New PIN (4-8 digits)",
        "pin_placeholder_repeat": "Repeat new PIN",
        "pin_err_format": "PIN must be numeric, 4-8 digits long.",
        "pin_err_mismatch": "PINs don't match, try again.",
        "pin_saved": "PIN saved successfully.",
        "pin_not_active": "PIN isn't active yet.",
        "pin_disable_confirm": "Disable PIN? You'll only be able to use the master password afterwards.",
        "pin_disabled": "PIN disabled.",
        "btn_save_pin": "Save PIN", "btn_disable_pin": "Disable PIN",

        # -- Auto Lock dialog --
        "al_dialog_title": "Auto Lock Settings — {name}",
        "al_intro": "Automatically re-lock & hide all currently open folders\nin this vault when the following conditions are met:",
        "al_idle_label": "No activity for:", "al_minutes_unit": "minutes",
        "al_trig_inactive": "No activity (idle) for the duration above",
        "al_trig_lock": "Computer locked (Windows Lock)",
        "al_trig_focus": "Valcanum loses focus",
        "al_note": "Note: \"Computer locked\" is detected via lightweight polling (checking for the lock-screen window every 5 seconds) - safe, doesn't touch the Windows message loop. \"Sleep\" and \"User logout\" aren't available yet: the safest way to detect both needs deeper integration that we aren't ready to install without crash risk.",
        "al_err_minutes": "Duration must be a whole number of at least 1 minute.",
        "al_lbl_inactive": "inactive", "al_lbl_lock": "computer locked", "al_lbl_sleep": "computer sleep",
        "al_lbl_logout": "logout", "al_lbl_focus": "app loses focus",
        "al_desc_on": "Active — {minutes} minutes idle. Triggers: {triggers}",
        "al_none_selected": "(none selected)",
        "al_desc_off": "Inactive — currently open folders won't be locked automatically.",

        # -- Clipboard Protection dialog --
        "cb_dialog_title": "Clipboard Protection Settings",
        "cb_prompt": "How many seconds before the clipboard is cleared automatically\nafter copying sensitive data (e.g. Recovery Key)?",
        "cb_seconds_unit": "seconds",
        "cb_err": "Enter a whole number of at least 5 seconds.",

        # -- Vault dialogs --
        "vault_new_title": "New Vault",
        "vault_name_new_label": "New vault name:",
        "vault_name_placeholder": "Example: Work, Personal, Projects",
        "vault_err_empty": "Vault name can't be empty.",
        "vault_pw_title": "Create Password for Vault '{name}'",
        "vault_pw_prompt": "Create a master password for this vault (at least 4 characters):",
        "btn_create_vault": "Create Vault",
        "vault_rename_title": "Rename Vault",
        "vault_name_label": "Vault name:",

        # -- Shared password dialog --
        "pw_placeholder": "Password", "pw_placeholder_repeat": "Repeat password",
        "pw_err_empty": "Password can't be empty.",
        "pw_err_short": "Password must be at least 4 characters.",
        "pw_err_mismatch": "Passwords don't match, try again.",
        "pw_forgot_link": "Forgot password? Use Recovery Key",

        # -- Recovery Key --
        "rk_regen_verify": "Verify to Recreate Recovery Key '{name}'",
        "rk_regen_confirm": "This vault already has a recovery key. Creating a new one will invalidate the OLD recovery key. Continue?",
        "rk_dialog_title": "Your Recovery Key",
        "rk_heading": "Recovery Key for vault '{name}'",
        "rk_save_warning": "Keep this somewhere SAFE (password manager, paper, etc.). It's shown only ONCE - once closed, it can't be viewed again (you'd have to create a new one, and the old one stops working).",
        "rk_scope_warning": "⚠ This recovery key is ONLY for resetting the vault login password (NTFS unlock, PIN, etc.). It CANNOT open files already encrypted via Encryption Mode with the old password - for that, the original password must be remembered/stored separately.",
        "rk_copied_title": "Copied",
        "rk_copied": "Recovery key copied. The clipboard will be cleared automatically in {seconds} seconds.",
        "rk_email_subject": "Valcanum Recovery Key - {name}",
        "rk_email_body": "Recovery Key for vault '{name}' in Valcanum:\n\n{key}\n\nKeep this email somewhere safe. This recovery key can only be used to reset the vault login password, not to open files already encrypted via Encryption Mode.",
        "btn_copy": "Copy", "btn_send_email": "Send by Email", "btn_saved_it": "I've Saved It",
        "rk_flow_none": "Vault '{name}' doesn't have a recovery key yet. Create one in Settings BEFORE forgetting your password (it can't be created now if you can't log in).",
        "rk_flow_title": "Forgot Password - Enter Recovery Key",
        "rk_flow_prompt": "Enter the recovery key for vault '{name}':",
        "rk_flow_wrong": "Wrong recovery key.",
        "rk_flow_ok_title": "Recovery Key Correct",
        "rk_flow_ok": "Recovery key correct. You'll now be asked to create a NEW master password.\n\nIMPORTANT: if this vault previously had folders encrypted via Encryption Mode with the OLD password, those folders will NOT be decryptable with the new password - the old password must still be remembered specifically for that.",
        "rk_flow_newpw_title": "Create New Password",
        "rk_flow_newpw_prompt": "Create a new master password (at least 4 characters):",
        "rk_flow_done": "Master password reset successfully.",

        # -- General verification prompts --
        "verify_vault_title": "Verify Vault Password '{name}'",
        "verify_default_title": "Verify Password",
        "master_pw_prompt": "Enter the master password for vault '{name}':",
        "master_pw_or_pin": "\n(or your PIN)",
        "wrong_pw_or_pin": "Wrong password/PIN.",
        "wrong_password": "Wrong password.",
        "msg_failed": "Failed",
        "enc_pw_prompt": "Enter the full master password for vault '{name}'\n(password required, not PIN - used directly as encryption key material):",
        "hello_ask": "Verify vault '{name}' with Windows Hello (PIN Hello/fingerprint/face - whichever is registered on the device)?\n\nChoose \"No\" to use the regular password/PIN.",
        "hello_prompt": "Verification to open vault '{name}' in Valcanum",
        "hello_failed": "Windows Hello verification failed:\n\n{detail}",
        "sk_verify_ask": "Verify vault '{name}' with Security Key (FIDO2, BETA)?\n\nChoose \"No\" to use the regular password/PIN.",
        "sk_verify_title": "Verify Security Key",
        "sk_touch": "Touch your security key now...",
        "sk_verify_failed": "Security Key verification failed:\n\n{detail}",

        # -- Decoy Vault --
        "decoy_setup_title": "Activate Decoy Vault?",
        "decoy_setup_confirm": "Decoy Vault creates a second hidden vault that only appears when the DECOY password is entered while opening this vault - the real password still shows the real vault as usual.\n\nIMPORTANT: this is NOT forensic-level protection. If Valcanum's config.json file is inspected directly by someone who understands its structure, the decoy vault's existence can still be seen. This feature is for the 'asked to open the vault in front of others' scenario, not for avoiding in-depth forensic analysis.\n\nContinue?",
        "decoy_pw_title": "Create Decoy Password",
        "decoy_pw_prompt": "Create the DECOY password for vault '{name}'\n(must be DIFFERENT from the real password, at least 4 characters):",
        "decoy_err_same": "The decoy password can't be the same as the real password.",
        "decoy_created": "Decoy Vault created successfully. Now fill it with 'ordinary' folders: select this vault again from the dropdown, enter the DECOY password (not the real one), then add folders as usual.",
        "decoy_none": "This vault doesn't have an active Decoy Vault.",
        "decoy_manage_title": "Manage Decoy Vault",
        "decoy_manage_head": "Decoy Vault is active for this vault.",
        "decoy_manage_desc": "To fill/check the folders inside it: select this vault again from the dropdown, then enter the decoy password (not the real password).",
        "decoy_change_title": "Change Decoy Password",
        "decoy_change_prompt": "Create a new decoy password (at least 4 characters):",
        "decoy_pw_changed": "Decoy password changed successfully.",
        "decoy_remove_confirm": "Deactivate & delete this Decoy Vault? The folders inside it will be removed from Valcanum's list (the actual folders on disk are NOT deleted).",
        "btn_change_decoy_pw": "Change Decoy Password", "btn_delete_decoy": "Delete Decoy Vault",
        "enter_vault_title": "Open Vault '{name}'",
        "enter_vault_prompt": "Enter the password for vault '{name}':",

        # -- Security Key --
        "sk_not_installed_msg": "The 'fido2' package isn't installed yet.\n\npip install fido2",
        "sk_register_title": "Register Security Key? (BETA)",
        "sk_register_confirm": "Plug your FIDO2 security key (e.g. YubiKey) into a USB port NOW, then click Yes. You'll be asked to touch the physical button on the key as soon as the process starts.\n\nThis feature is still BETA - if it fails, the vault stays safe to use via password/PIN as usual.",
        "sk_registering_title": "Registering Security Key",
        "sk_registered_ok": "Security Key registered successfully.",
        "sk_remove_confirm": "Unregister the Security Key from this vault?",
        "sk_removed": "Security Key unregistered.",

        # -- Folder actions: status, progress, messages --
        "st_hidden": "🙈 Hidden", "st_visible": "👁 Visible",
        "st_locked": "🔒 Locked", "st_unlocked": "🔓 Unlocked",
        "st_encrypted": "🔐 Encrypted", "st_not_encrypted": "— Not Encrypted",
        "prog_hiding": "Hiding Folders...", "prog_showing": "Showing Folders...",
        "prog_locking": "Locking Folders...", "prog_unlocking": "Unlocking Folders...",
        "prog_lockhide": "Locking & Hiding...", "prog_unlockshow": "Unlocking & Showing...",
        "prog_encrypting": "Encrypting Folders (AES-256-GCM)...", "prog_decrypting": "Decrypting Folders...",
        "pwt_lock": "Confirm Password to Lock",
        "pwt_unlock": "Confirm Password to Unlock",
        "pwt_lockhide": "Confirm Password to Lock & Hide",
        "pwt_unlockshow": "Confirm Password to Unlock & Show",
        "pwt_encrypt": "Password to Encrypt", "pwt_decrypt": "Password to Decrypt",
        "v_ok_status": "had their visibility changed successfully", "v_fail_changed": "changed",
        "v_ok_lockstatus": "had their lock status changed successfully",
        "v_ok_lockhide": "locked & hidden successfully", "v_fail_processed": "processed",
        "v_ok_unlockshow": "unlocked & shown successfully", "v_fail_opened": "unlocked",
        "v_ok_encrypted": "encrypted successfully", "v_fail_encrypted": "encrypted",
        "v_ok_decrypted": "decrypted successfully", "v_fail_decrypted": "decrypted",
        "res_ok": "{n} folder(s) {verb}.",
        "res_fail": "{n} folder(s) FAILED to be {verb}:",
        "res_title_partial": "Finished (partially failed)",
        "m_select_first": "Check one or more folders in the list first.",
        "m_same_visibility": "All selected folders are already in the requested visibility state.",
        "m_same_lock": "All selected folders are already in the requested lock state.",
        "m_locked_first": "These folders are still locked (NTFS) - unlock them before encrypting:\n",
        "m_skipped_encrypted": "{n} folder(s) skipped (already encrypted):\n",
        "m_none_encrypted": "None of the checked folders are encrypted.",
        "enc_fail": "{failed} of {total} files failed to encrypt (the folder may be partially encrypted, check manually)",
        "dec_fail": "{failed} of {total} files failed to decrypt (probably wrong password, or the file is corrupted/tampered with)",
        "m_remove_blocked": "These folders are still hidden/locked/encrypted - restore them to normal first before removing them from the list:\n",
        "m_remove_confirm": "Remove the selected folders from the list? (the folders themselves won't be deleted)",
        "add_dialog_title": "Choose the folder to add",
        "m_dup_same": "This folder is already in this vault's list.",
        "m_dup_other": "This folder is already registered in vault '{name}'.\n\nA folder may only exist in one vault - because lock/hide works at the physical folder level, registering the same folder in two vaults would make its lock state always follow along (unlocking in one vault automatically unlocks it in the other too).",
        "dup_title": "Folder Registered in More Than One Vault",
        "dup_line": "- {path} (in vaults: {vaults})",
        "dup_body": "Found folders registered in more than one vault (from before this validation existed). The lock/hide state of these folders will always 'follow along' in every vault that has them, because physically they're the same folder.\n\n",
        "dup_suggest": "\n\nSuggestion: restore this folder's state (unlock & show), then remove it from one of the vaults' lists so it only remains in one vault.",

        # -- Dashboard (status values) --
        "dash_str_strong": "Strong", "dash_str_medium": "Medium", "dash_str_weak": "Weak", "dash_str_unknown": "Unknown",
        "dash_enc_active": "AES-256-GCM ({n} of {total} folders)",
        "dash_enc_none": "No folders encrypted yet",
        "dash_enc_note": "AES-256-GCM encryption is available on the '🔐 Encryption' page - separate from Hide/Lock mode.",
        "dash_al_minutes": "{minutes} minutes", "dash_off": "Off", "dash_on": "Enabled",

        # -- First run --
        "welcome_title": "Welcome",
        "welcome_body": "This is the first time you're running Valcanum.\nPlease create a master password first.",
        "firstpw_title": "Create Master Password",
        "firstpw_prompt": "Create a master password (at least 4 characters):",
        "firstpw_done": "Master password created successfully.",
        "rk_offer_title": "Create Recovery Key?",
        "rk_offer_body": "Recommended: create a Recovery Key now in case you forget your password later. It can only be created while you still remember your password (not after forgetting). Create it now?",

        # -- About --
        "about_version": "Version {v}",
        "about_desc": "A desktop app to protect your private folders: hide,\nlock, and truly encrypt (AES-256-GCM), with multi-vault,\nauto-lock, decoy vault, and many other security features.",
        "about_built": "Built with Python, CustomTkinter, cryptography, argon2-cffi, and fido2.",
        "about_formerly": "Formerly known as Vaultix.",

        # -- Progress dialog --
        "prog_status0": "Processing 0 of {n} folders...",
        "prog_status": "Processing {i} of {n}:\n{path}",
        "prog_wait": "Large folders may take a while, please wait.",

        # -- Folder Access History --
        "ah_title": "Folder Access History",
        "ah_tab_light": "Lightweight History (Windows Built-in)", "ah_tab_full": "Full History (Audit Log)",
        "ah_light_desc": "Shows folders/files recently opened, based on data\nWindows already records itself (Recent Items & registry MRU).\nLightweight (no admin, no setup), but does NOT cover access via\nCommand Prompt/PowerShell or non-Explorer apps, and doesn't\nrecord who/which process accessed them.",
        "ah_col_name": "Name", "ah_col_path": "Location", "ah_col_type": "Type", "ah_col_source": "Source",
        "ah_win_only": "This feature only works on Windows.",
        "ah_no_pywin32": "Note: the 'pywin32' module isn't installed, so 'Recent Items' can't be read (run: pip install pywin32). Registry MRU data is still shown.",
        "ah_none_found": " No history found yet.",
        "ah_full_warn": "This mode records EVERY access attempt (read/write/delete, successful\nor denied) to folders you enable auditing on - including via\nCommand Prompt/PowerShell/any app. Requires Administrator, must be\nenabled manually per folder, and can produce many log entries\nif the folder is accessed often.",
        "ah_not_admin": "\n\n⚠ The app is NOT running as Administrator - features in this tab won't work. Close the app, right-click main.py/Valcanum.exe, choose \"Run as administrator\".",
        "ah_need_admin_title": "Administrator Required",
        "ah_need_admin": "Run Valcanum as Administrator first.",
        "ah_policy_fail": "Couldn't enable the audit policy:\n{err}",
        "ah_v_ok_on": "had auditing enabled successfully", "ah_v_fail_on": "enabled",
        "ah_v_ok_off": "had auditing disabled successfully", "ah_v_fail_off": "disabled",
        "btn_audit_on": "Enable Audit for Checked Folders",
        "btn_audit_off": "Disable Audit for Checked Folders",
        "ah_col_user": "User", "ah_col_pathfile": "Folder/File", "ah_col_access": "Access Type",
        "ah_col_process": "Process", "ah_col_result": "Result",
        "ah_status_initial": "Click \"Refresh Audit Log\" to load data (only shows folders that have auditing enabled).",
        "ah_status_need_admin": "Administrator required to read the Security Event Log.",
        "ah_status_read_fail": "Failed to read log: {err}",
        "ah_status_shown": "Showing {n} events (from folders that have auditing enabled).",
        "btn_refresh_audit": "Refresh Audit Log",

        # -- Backend function messages --
        "fb_fido_missing": "The 'fido2' package isn't installed. Run: pip install fido2",
        "fb_fido_missing_short": "The 'fido2' package isn't installed.",
        "fb_fido_nodevice": "No FIDO2 security key detected. Make sure it's plugged into a USB port.",
        "fb_fido_register_fail": "Failed to register security key: {err}",
        "fb_verified": "Verified successfully.",
        "fb_fido_verify_fail": "Verification failed (the security key may not match, or wasn't touched in time): {err}",
        "fb_audit_read_fail": "Failed to read the Security Event Log",
        "fb_audit_need_admin": "\n\nMake sure the app is run as Administrator.",
        "fb_no_response": "No response.",
        "fb_not_encrypted_file": "Not a Valcanum-encrypted file: {path}",
        "fb_bad_filename": "File name doesn't match Valcanum's format: {path}",
        "cp_old_title": "Verify Old Password",
        "cp_new_title": "New Password",
        "cp_new_prompt": "Enter the new master password (at least 4 characters):",
        "cp_done": "Master password changed successfully.",

        # -- Delete Vault --
        "dv_last": "Can't delete the last vault - at least 1 vault must remain.",
        "dv_decoy_warn": "\n\nThis vault has a linked Decoy Vault - the decoy will be deleted too.",
        "dv_confirm": "Remove vault '{name}' from Valcanum's list?\n\nFolders still hidden/locked in this vault will NOT be unlocked automatically - make sure they're unlocked before deleting the vault.",
    },
}

_CURRENT_LANG = "id"


def set_current_language(code: str):
    """Bahasa aktif untuk fungsi module-level (yang tidak punya akses ke self.tr)."""
    global _CURRENT_LANG
    _CURRENT_LANG = code if code in TRANSLATIONS else "id"


def t(key: str, **kw) -> str:
    text = TRANSLATIONS.get(_CURRENT_LANG, TRANSLATIONS["id"]).get(key, TRANSLATIONS["id"].get(key, key))
    return text.format(**kw) if kw else text


FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_NORMAL = 0x80

IS_WINDOWS = sys.platform.startswith("win")
CURRENT_USER = os.environ.get("USERNAME", "")

COINIT_APARTMENTTHREADED = 0x2


def init_com_sta():
    """Inisialisasi COM sebagai STA (Single-Threaded Apartment) sekali di
    awal aplikasi. Beberapa API butuh ini terpasang lebih dulu sebelum
    dipanggil dari thread manapun, termasuk Windows Hello (UserConsentVerifier)
    yang menampilkan UI native - tanpa ini akan gagal dengan error semacam
    'The group or resource is not in the correct state'. Aman dipanggil
    berkali-kali (kalau sudah terinisialisasi, cukup diabaikan)."""
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Penyimpanan konfigurasi
# ---------------------------------------------------------------------------

def ensure_app_dir():
    os.makedirs(APP_DIR, exist_ok=True)


def migrate_old_app_dir():
    """Migrasi otomatis dari folder config versi lama (%USERPROFILE%\\.vaultix,
    sebelum aplikasi berganti nama jadi Valcanum) ke folder baru
    (%USERPROFILE%\\.valcanum) - supaya semua vault, folder terdaftar, dan
    pengaturan pengguna lama tidak hilang setelah update. Aman dipanggil
    berkali-kali; hanya bertindak kalau folder baru belum punya config."""
    if os.path.exists(CONFIG_PATH):
        return
    if not os.path.exists(OLD_CONFIG_PATH):
        return
    try:
        ensure_app_dir()
        shutil.copy2(OLD_CONFIG_PATH, CONFIG_PATH)
    except Exception:
        pass


def new_vault_dict(name: str) -> dict:
    return {
        "name": name,
        "salt": None, "password_hash": None, "password_strength": None,
        "pin_enabled": False, "pin_hash": None, "pin_salt": None,
        "windows_hello_enabled": False,
        "security_key_credential": None,  # kredensial FIDO2 (hex), BETA/eksperimental
        "recovery_key_hash": None, "recovery_key_salt": None, "recovery_key_created_at": None,
        "decoy_vault_id": None,  # kalau diisi, vault ini punya Decoy Vault tertaut
        "is_decoy": False,  # True kalau vault ini SENDIRI adalah decoy (tersembunyi dari dropdown)
        "folders": [],
        "auto_lock_enabled": False, "auto_lock_minutes": 5,
        "auto_lock_triggers": {"inactive": True, "lock": True, "focus_loss": False},
        "encryption_enabled": False,  # placeholder - baru aktif setelah roadmap #7 (Mode Encryption) selesai
    }


def load_config():
    migrate_old_app_dir()
    ensure_app_dir()
    if not os.path.exists(CONFIG_PATH):
        vault_id = secrets.token_hex(4)
        return {
            "theme": "System", "activity_log": [], "screenshot_protection_enabled": False,
            "clipboard_protection_enabled": True, "clipboard_auto_clear_seconds": 30, "language": "id",
            "color_theme": "ocean-blue",
            "vaults": {vault_id: new_vault_dict("Personal")},
            "active_vault": vault_id,
        }
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    # Migrasi dari format lama (locked_folders) ke format single-vault "folders"
    if "folders" not in data and "locked_folders" in data:
        migrated = []
        for entry in data.get("locked_folders", []):
            migrated.append({"path": entry["path"], "hidden": entry.get("locked", True), "locked": False})
        data["folders"] = migrated

    # Migrasi dari format single-vault (versi sebelum Multiple Vault) ke struktur "vaults"
    if "vaults" not in data:
        vault_id = secrets.token_hex(4)
        vault = new_vault_dict("Personal")
        vault["salt"] = data.get("salt")
        vault["password_hash"] = data.get("password_hash")
        vault["password_strength"] = data.get("password_strength")
        vault["pin_enabled"] = data.get("pin_enabled", False)
        vault["pin_hash"] = data.get("pin_hash")
        vault["pin_salt"] = data.get("pin_salt")
        vault["folders"] = data.get("folders", [])
        vault["auto_lock_enabled"] = data.get("auto_lock_enabled", False)
        vault["auto_lock_minutes"] = data.get("auto_lock_minutes", 5)
        vault["auto_lock_triggers"] = data.get(
            "auto_lock_triggers", {"inactive": True, "lock": True, "focus_loss": False}
        )
        data = {
            "theme": data.get("theme", "System"),
            "activity_log": data.get("activity_log", []),
            "vaults": {vault_id: vault},
            "active_vault": vault_id,
        }

    data.setdefault("theme", "System")
    data.setdefault("activity_log", [])
    data.setdefault("screenshot_protection_enabled", False)
    data.setdefault("clipboard_protection_enabled", True)
    data.setdefault("clipboard_auto_clear_seconds", 30)
    data.setdefault("language", "id")
    data.setdefault("color_theme", "ocean-blue")
    if not data.get("vaults"):
        vault_id = secrets.token_hex(4)
        data["vaults"] = {vault_id: new_vault_dict("Personal")}
        data["active_vault"] = vault_id
    if data.get("active_vault") not in data["vaults"]:
        data["active_vault"] = next(iter(data["vaults"]))
    for vault in data["vaults"].values():
        vault.setdefault("folders", [])
        vault.setdefault("pin_enabled", False)
        vault.setdefault("windows_hello_enabled", False)
        vault.setdefault("security_key_credential", None)
        vault.setdefault("recovery_key_hash", None)
        vault.setdefault("recovery_key_salt", None)
        vault.setdefault("recovery_key_created_at", None)
        vault.setdefault("decoy_vault_id", None)
        vault.setdefault("is_decoy", False)
        vault.setdefault("auto_lock_enabled", False)
        vault.setdefault("auto_lock_minutes", 5)
        vault.setdefault("auto_lock_triggers", {"inactive": True, "lock": True, "focus_loss": False})
        vault.setdefault("encryption_enabled", False)
        for entry in vault.get("folders", []):
            entry.setdefault("encrypted", False)
    return data


def save_config(config):
    ensure_app_dir()
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)


MAX_LOG_ENTRIES = 500


def log_event(config, message: str):
    """Catat satu kejadian ke Security Activity Log lalu simpan langsung."""
    entry = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "event": message}
    config.setdefault("activity_log", []).append(entry)
    if len(config["activity_log"]) > MAX_LOG_ENTRIES:
        config["activity_log"] = config["activity_log"][-MAX_LOG_ENTRIES:]
    save_config(config)


def hash_password(password: str, salt: bytes) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return dk.hex()


def evaluate_password_strength(password: str) -> str:
    length = len(password)
    variety = sum([
        any(c.islower() for c in password),
        any(c.isupper() for c in password),
        any(c.isdigit() for c in password),
        any(not c.isalnum() for c in password),
    ])
    if length >= 12 and variety >= 3:
        return "Kuat"
    if length >= 8 and variety >= 2:
        return "Sedang"
    return "Lemah"


def set_master_password(vault: dict, password: str):
    """Set password master UNTUK SATU VAULT. Tidak menyimpan ke disk -
    pemanggil wajib memanggil save_config(config_data) setelahnya."""
    salt = secrets.token_bytes(16)
    vault["salt"] = salt.hex()
    vault["password_hash"] = hash_password(password, salt)
    vault["password_strength"] = evaluate_password_strength(password)


def verify_password(vault: dict, password: str) -> bool:
    if not vault.get("salt") or not vault.get("password_hash"):
        return False
    salt = bytes.fromhex(vault["salt"])
    return hash_password(password, salt) == vault["password_hash"]


def set_pin(vault: dict, pin: str):
    salt = secrets.token_bytes(16)
    vault["pin_salt"] = salt.hex()
    vault["pin_hash"] = hash_password(pin, salt)
    vault["pin_enabled"] = True


def verify_pin(vault: dict, pin: str) -> bool:
    if not vault.get("pin_enabled") or not vault.get("pin_hash") or not vault.get("pin_salt"):
        return False
    salt = bytes.fromhex(vault["pin_salt"])
    return hash_password(pin, salt) == vault["pin_hash"]


def disable_pin(vault: dict):
    vault["pin_enabled"] = False
    vault["pin_hash"] = None
    vault["pin_salt"] = None


# ---------------------------------------------------------------------------
# Recovery Key: cara reset PASSWORD LOGIN vault kalau lupa.
# ---------------------------------------------------------------------------
#
# PENTING - batasan yang harus selalu jelas ke pengguna: recovery key ini
# HANYA bisa mereset password login vault (dipakai untuk buka kunci NTFS,
# PIN, dll). Recovery key TIDAK BISA mendekripsi file yang sudah dienkripsi
# lewat Mode Encryption dengan password lama, karena kunci AES-nya
# diturunkan langsung dari string password itu sendiri lewat Argon2id -
# tidak ada jalan pintas tanpa menghancurkan keamanan enkripsinya sendiri.

def generate_recovery_key() -> str:
    raw = secrets.token_hex(16).upper()  # 32 karakter hex
    return "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))  # XXXX-XXXX-...x8


def set_recovery_key(vault: dict, raw_key: str):
    salt = secrets.token_bytes(16)
    vault["recovery_key_salt"] = salt.hex()
    vault["recovery_key_hash"] = hash_password(raw_key.strip().upper(), salt)
    vault["recovery_key_created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def verify_recovery_key(vault: dict, raw_key: str) -> bool:
    if not vault.get("recovery_key_hash") or not vault.get("recovery_key_salt"):
        return False
    salt = bytes.fromhex(vault["recovery_key_salt"])
    return hash_password(raw_key.strip().upper(), salt) == vault["recovery_key_hash"]


def open_email_draft(subject: str, body: str):
    """Buka aplikasi email default pengguna dengan draft sudah terisi,
    lewat mailto: - Valcanum tidak pernah menyimpan/mengirim email sendiri,
    tidak butuh kredensial SMTP apa pun."""
    url = "mailto:?subject=" + urllib.parse.quote(subject) + "&body=" + urllib.parse.quote(body)
    webbrowser.open(url)


# ---------------------------------------------------------------------------
# Auto Lock: deteksi idle time (Windows API GetLastInputInfo)
# ---------------------------------------------------------------------------

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def get_idle_seconds() -> float:
    if not IS_WINDOWS:
        return 0.0
    lii = _LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    millis = ctypes.windll.kernel32.GetTickCount() - lii.dwTime
    return millis / 1000.0


def is_session_locked() -> bool:
    """Deteksi 'komputer dikunci' dengan cara AMAN (polling biasa, tanpa
    menyentuh message loop Windows): cek apakah jendela foreground saat
    ini milik proses LogonUI.exe - itu proses yang menampilkan layar kunci
    Windows. Tidak akurat 100% di semua skenario, tapi tidak berisiko
    merusak memori seperti pendekatan WNDPROC subclassing sebelumnya."""
    if not IS_WINDOWS:
        return False
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = ctypes.c_ulong()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return False
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        hproc = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not hproc:
            return False
        try:
            buf = ctypes.create_unicode_buffer(260)
            size = ctypes.c_ulong(260)
            ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size))
            if not ok:
                return False
            return os.path.basename(buf.value).lower() == "logonui.exe"
        finally:
            ctypes.windll.kernel32.CloseHandle(hproc)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Screenshot/Screen-Recording Protection (SetWindowDisplayAffinity)
# ---------------------------------------------------------------------------
#
# CATATAN FEASIBILITY PENTING: ini HANYA melindungi jendela Valcanum sendiri
# (daftar folder, Recovery Key, dialog password, dsb) - TIDAK BISA
# melindungi isi folder asli yang dibuka lewat File Explorer, karena itu
# proses Windows terpisah yang tidak kita kendalikan. Bukan proteksi
# per-folder, melainkan proteksi untuk jendela aplikasi Valcanum.
#
# Windows tidak membedakan API antara "screenshot" dan "perekaman layar" -
# WDA_EXCLUDEFROMCAPTURE memblokir keduanya sekaligus (termasuk saat
# remote desktop/screen share): jendela akan tampil hitam/kosong di hasil
# tangkapan, tapi tetap normal buat yang melihat langsung di layarnya.
# Butuh Windows 10 versi 2004 (Mei 2020) ke atas.

WDA_NONE = 0x0
WDA_EXCLUDEFROMCAPTURE = 0x11


def set_window_capture_protection(hwnd, enable: bool) -> bool:
    if not IS_WINDOWS or not hwnd:
        return False
    try:
        affinity = WDA_EXCLUDEFROMCAPTURE if enable else WDA_NONE
        return bool(ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, affinity))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Clipboard Protection (fitur #12)
# ---------------------------------------------------------------------------
#
# Dua lapis perlindungan untuk teks sensitif yang disalin dari Valcanum
# (mis. Recovery Key):
# 1. Salin dengan format clipboard khusus Windows yang mengecualikan data
#    dari Clipboard History (Win+V) dan Cloud Clipboard sync - dokumentasi
#    Microsoft menyebut ini "CanIncludeInClipboardHistory" dan
#    "CanUploadToCloudClipboard" (dipakai juga oleh aplikasi password
#    manager lain). Pakai Win32 API klasik langsung (OpenClipboard/
#    SetClipboardData), BUKAN WinRT/COM - risikonya jauh lebih rendah
#    daripada kasus Windows Hello.
# 2. Auto-clear: clipboard dibersihkan otomatis beberapa detik setelah
#    disalin (kalau isinya masih sama - tidak akan menghapus kalau user
#    sudah menyalin sesuatu yang lain di antaranya).

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def copy_to_clipboard_protected(text: str, exclude_from_history: bool = True) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        if not user32.OpenClipboard(None):
            return False
        try:
            user32.EmptyClipboard()

            data = text.encode("utf-16-le") + b"\x00\x00"
            h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not h_mem:
                return False
            ptr = kernel32.GlobalLock(h_mem)
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(h_mem)
            if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
                return False

            if exclude_from_history:
                for fmt_name in (
                    "ExcludeClipboardContentFromMonitorProcessing",
                    "CanIncludeInClipboardHistory",
                    "CanUploadToCloudClipboard",
                ):
                    try:
                        fmt = user32.RegisterClipboardFormatW(fmt_name)
                        if not fmt:
                            continue
                        val = (0).to_bytes(4, "little")  # DWORD 0 = tidak diizinkan
                        h_mem2 = kernel32.GlobalAlloc(GMEM_MOVEABLE, 4)
                        if h_mem2:
                            ptr2 = kernel32.GlobalLock(h_mem2)
                            ctypes.memmove(ptr2, val, 4)
                            kernel32.GlobalUnlock(h_mem2)
                            user32.SetClipboardData(fmt, h_mem2)
                    except Exception:
                        continue  # satu format gagal tidak menggagalkan yang lain
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Security Key (FIDO2) - STATUS: BETA/EKSPERIMENTAL
# ---------------------------------------------------------------------------
#
# Beda dari Windows Hello (yang gagal karena butuh interop WinRT tingkat
# rendah): fitur ini pakai package resmi Yubico 'python-fido2', yang
# berkomunikasi LANGSUNG ke perangkat FIDO2 lewat USB HID - tidak lewat
# WinRT/COM sama sekali, jadi tidak berisiko masalah apartment/interop
# yang sama seperti kasus Windows Hello. TAPI tetap ditandai BETA karena
# interaksi hardware fisik (harus disentuh) dan variasi antar merek kunci
# keamanan belum bisa diuji menyeluruh tanpa hardware asli.
#
# Semua fungsi di bawah dibungkus try/except penuh dan TIDAK PERNAH
# membuat aplikasi crash walau kunci keamanan berperilaku di luar dugaan -
# paling buruk hanya menampilkan pesan gagal.

FIDO2_RP_ID = "vaultix.local"  # SENGAJA tidak diganti "valcanum.local" - akan membuat kredensial Security Key yang sudah terdaftar jadi tidak valid
FIDO2_ORIGIN = "https://vaultix.local"  # murni identitas kriptografis lokal, tidak pernah diakses via internet


def list_fido2_devices():
    if not HAS_FIDO2 or not IS_WINDOWS:
        return []
    try:
        return list(CtapHidDevice.list_devices())
    except Exception:
        return []


if HAS_FIDO2:
    class _SilentFido2Interaction(UserInteraction):
        """User cukup menyentuh tombol fisik di kunci keamanan - tidak ada
        prompt PIN/UV tambahan yang kita minta di level ini."""
        def prompt_up(self):
            pass

        def request_pin(self, permissions, rd_id):
            return None

        def request_uv(self, permissions, rd_id):
            return True


def _make_fido2_client(device):
    collector = DefaultClientDataCollector(FIDO2_ORIGIN)
    return Fido2Client(device, collector, user_interaction=_SilentFido2Interaction())


def register_security_key(vault_name: str):
    """Registrasi kunci keamanan FIDO2 baru untuk sebuah vault. BLOCKING -
    user harus menyentuh kunci keamanan fisik. Mengembalikan
    (berhasil: bool, credential_hex_atau_pesan_error: str)."""
    if not HAS_FIDO2:
        return False, t("fb_fido_missing")
    if not IS_WINDOWS:
        return False, "Fitur ini hanya tersedia di Windows."
    try:
        devices = list_fido2_devices()
        if not devices:
            return False, t("fb_fido_nodevice")
        device = devices[0]
        client = _make_fido2_client(device)
        server = Fido2Server(PublicKeyCredentialRpEntity(id=FIDO2_RP_ID, name="Valcanum"))
        user = PublicKeyCredentialUserEntity(
            id=secrets.token_bytes(16), name=vault_name, display_name=vault_name,
        )
        create_options, state = server.register_begin(user, user_verification="discouraged")
        result = client.make_credential(create_options.public_key)
        auth_data = server.register_complete(state, result)
        return True, auth_data.credential_data.hex()
    except Exception as e:
        return False, t("fb_fido_register_fail", err=e)


def verify_security_key(credential_hex: str):
    """Minta user menyentuh kunci keamanan untuk verifikasi. BLOCKING.
    Mengembalikan (berhasil: bool, pesan: str)."""
    if not HAS_FIDO2:
        return False, t("fb_fido_missing_short")
    if not IS_WINDOWS:
        return False, "Fitur ini hanya tersedia di Windows."
    try:
        devices = list_fido2_devices()
        if not devices:
            return False, t("fb_fido_nodevice")
        device = devices[0]
        cred_data = AttestedCredentialData(bytes.fromhex(credential_hex))
        client = _make_fido2_client(device)
        server = Fido2Server(PublicKeyCredentialRpEntity(id=FIDO2_RP_ID, name="Valcanum"))
        request_options, state = server.authenticate_begin(credentials=[cred_data])
        result = client.get_assertion(request_options.public_key)
        response = result.get_response(0)
        server.authenticate_complete(state, [cred_data], response)
        return True, t("fb_verified")
    except Exception as e:
        return False, t("fb_fido_verify_fail", err=e)


# ---------------------------------------------------------------------------
# Windows Hello (PIN Hello / Fingerprint / Face) via UserConsentVerifier
# ---------------------------------------------------------------------------
#
# STATUS: DINONAKTIFKAN SEMENTARA (belum siap).
#
# Windows menyediakan satu API abstrak (UserConsentVerifier) yang otomatis
# memunculkan metode verifikasi yang sudah didaftarkan user di perangkatnya
# sendiri (PIN Hello, sidik jari, atau wajah). Tapi API polos yang dipakai
# `winsdk` (RequestVerificationAsync tanpa HWND) ternyata dirancang untuk
# aplikasi UWP, bukan aplikasi desktop klasik seperti Valcanum - selalu
# gagal dengan error "The group or resource is not in the correct state"
# di aplikasi non-UWP, bahkan setelah COM diinisialisasi STA dengan benar.
#
# Perbaikan yang benar butuh interop tingkat rendah (IUserConsentVerifierInterop
# dengan HWND eksplisit) yang berisiko sama seperti insiden WNDPROC
# sebelumnya. Untuk sekarang, fitur ini DIMATIKAN TOTAL lewat flag di bawah
# supaya tidak ada percobaan verifikasi yang pasti gagal - password dan PIN
# tetap jadi metode verifikasi utama. Set True lagi kalau di masa depan ada
# implementasi interop yang sudah teruji aman.

WINDOWS_HELLO_FEATURE_ENABLED = False


def windows_hello_available() -> bool:
    if not WINDOWS_HELLO_FEATURE_ENABLED:
        return False
    if not IS_WINDOWS:
        return False
    try:
        from winsdk.windows.security.credentials.ui import (
            UserConsentVerifier, UserConsentVerifierAvailability,
        )

        async def _check():
            return await UserConsentVerifier.check_availability_async()

        result = asyncio.run(_check())
        return result == UserConsentVerifierAvailability.AVAILABLE
    except Exception:
        return False


def request_windows_hello_verification(message: str):
    """Tampilkan prompt Windows Hello (native, dikelola penuh oleh Windows).
    Blocking sampai user selesai verifikasi atau membatalkan.
    Mengembalikan tuple (berhasil: bool, keterangan: str) - keterangan
    berisi alasan spesifik kalau gagal, supaya bisa didiagnosis."""
    if not IS_WINDOWS:
        return False, "Fitur ini hanya tersedia di Windows."
    try:
        from winsdk.windows.security.credentials.ui import (
            UserConsentVerifier, UserConsentVerificationResult,
        )

        async def _verify():
            return await UserConsentVerifier.request_verification_async(message)

        result = asyncio.run(_verify())
        mapping = {
            UserConsentVerificationResult.VERIFIED: (True, "Berhasil diverifikasi."),
            UserConsentVerificationResult.DEVICE_NOT_PRESENT: (
                False, "Perangkat verifikasi (sensor sidik jari/kamera) tidak terdeteksi di komputer ini."
            ),
            UserConsentVerificationResult.NOT_CONFIGURED_FOR_USER: (
                False, "Windows Hello belum diatur untuk akun Windows ini. "
                       "Atur dulu lewat Settings > Accounts > Sign-in options."
            ),
            UserConsentVerificationResult.DISABLED_BY_POLICY: (
                False, "Windows Hello dinonaktifkan oleh kebijakan sistem/organisasi di komputer ini."
            ),
            UserConsentVerificationResult.DEVICE_BUSY: (
                False, "Perangkat verifikasi sedang sibuk/dipakai proses lain, coba lagi sesaat lagi."
            ),
            UserConsentVerificationResult.RETRIES_EXHAUSTED: (
                False, "Terlalu banyak percobaan gagal berturut-turut, coba lagi beberapa saat lagi."
            ),
            UserConsentVerificationResult.CANCELED: (False, "Verifikasi dibatalkan oleh pengguna."),
        }
        if result in mapping:
            return mapping[result]
        return False, f"Gagal dengan kode hasil: {result}"
    except ImportError:
        return False, "Package 'winsdk' belum terinstall. Jalankan: pip install winsdk"
    except Exception as e:
        return False, f"Terjadi error teknis saat memanggil Windows Hello: {e}"


# ---------------------------------------------------------------------------
# Mode Encryption: AES-256-GCM (AEAD) + Argon2id + salt/nonce acak per file
# ---------------------------------------------------------------------------
#
# Ini MENU TERPISAH dari mode Sembunyikan/Kunci di atas (yang berbasis
# atribut Windows + izin NTFS, TIDAK mengubah isi file). Mode ini
# benar-benar mengenkripsi ISI setiap file dalam folder - walaupun
# seseorang mengambil hard disk/SSD dan membaca file secara langsung
# (bypass Windows sepenuhnya), isinya tetap acak tanpa password yang
# benar.
#
# Format file terenkripsi (ekstensi ditambah .vaultixenc):
#   MAGIC(5 byte "VLTX1") + SALT(16 byte) + NONCE(12 byte) + CIPHERTEXT+TAG
#
# - Argon2id menurunkan kunci AES-256 dari password, dengan salt acak
#   PER FILE (bukan dipakai ulang) - parameter: time_cost=3,
#   memory_cost=64 MB, parallelism=4.
# - AES-256-GCM adalah AEAD: authentication tag sudah termasuk otomatis
#   di akhir ciphertext, jadi setiap file dirusak/diotak-atik akan
#   ketahuan saat didekripsi (gagal dengan error, bukan data korup diam-diam).
#
# CATATAN: nilai di bawah ini (ENC_MAGIC & ENC_SUFFIX) SENGAJA TIDAK diganti
# mengikuti rebranding Vaultix -> Valcanum, supaya file yang sudah terlanjur
# dienkripsi dengan versi sebelumnya tetap bisa didekripsi tanpa masalah.

ENC_MAGIC = b"VLTX1"
ENC_SUFFIX = ".vaultixenc"


def derive_key_argon2id(password: str, salt: bytes) -> bytes:
    return hash_secret_raw(
        secret=password.encode("utf-8"), salt=salt,
        time_cost=3, memory_cost=65536, parallelism=4, hash_len=32, type=Argon2Type.ID,
    )


def encrypt_file(path: str, password: str):
    with open(path, "rb") as f:
        plaintext = f.read()
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    key = derive_key_argon2id(password, salt)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, None)
    new_path = path + ENC_SUFFIX
    with open(new_path, "wb") as f:
        f.write(ENC_MAGIC + salt + nonce + ciphertext)
    os.remove(path)


def decrypt_file(path: str, password: str):
    with open(path, "rb") as f:
        data = f.read()
    if data[:5] != ENC_MAGIC:
        raise ValueError(t("fb_not_encrypted_file", path=path))
    salt, nonce, ciphertext = data[5:21], data[21:33], data[33:]
    key = derive_key_argon2id(password, salt)
    plaintext = AESGCM(key).decrypt(nonce, ciphertext, None)  # exception kalau password salah/rusak
    if not path.endswith(ENC_SUFFIX):
        raise ValueError(t("fb_bad_filename", path=path))
    new_path = path[: -len(ENC_SUFFIX)]
    with open(new_path, "wb") as f:
        f.write(plaintext)
    os.remove(path)


def encrypt_folder(folder_path: str, password: str):
    """Enkripsi semua file dalam folder (rekursif). Mengembalikan
    (jumlah_berhasil, [(path, error), ...] yang gagal)."""
    success, failed = 0, []
    for root, _dirs, files in os.walk(folder_path):
        for name in files:
            if name.endswith(ENC_SUFFIX):
                continue  # sudah terenkripsi, lewati
            full_path = os.path.join(root, name)
            try:
                encrypt_file(full_path, password)
                success += 1
            except Exception as e:
                failed.append((full_path, str(e)))
    return success, failed


def decrypt_folder(folder_path: str, password: str):
    """Dekripsi semua file .vaultixenc dalam folder (rekursif)."""
    success, failed = 0, []
    for root, _dirs, files in os.walk(folder_path):
        for name in files:
            if not name.endswith(ENC_SUFFIX):
                continue
            full_path = os.path.join(root, name)
            try:
                decrypt_file(full_path, password)
                success += 1
            except Exception as e:
                failed.append((full_path, str(e)))
    return success, failed


# ---------------------------------------------------------------------------
# Aksi: SEMBUNYIKAN (atribut folder)
# ---------------------------------------------------------------------------

def set_folder_hidden(path: str, hidden: bool):
    if not IS_WINDOWS:
        raise RuntimeError("Fitur ini hanya berjalan di Windows.")
    attrs = (FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM) if hidden else FILE_ATTRIBUTE_NORMAL
    ok = ctypes.windll.kernel32.SetFileAttributesW(path, attrs)
    if not ok:
        raise ctypes.WinError()


# ---------------------------------------------------------------------------
# Aksi: KUNCI (izin NTFS lewat icacls - blokir akses sungguhan)
# ---------------------------------------------------------------------------

def lock_folder_access(path: str):
    if not IS_WINDOWS:
        raise RuntimeError("Fitur ini hanya berjalan di Windows.")
    user = CURRENT_USER or os.getlogin()
    # PENTING: pakai "M" (Modify), BUKAN "F" (Full Control).
    # Full Control mencakup hak WRITE_DAC/WRITE_OWNER (hak mengubah izin
    # folder itu sendiri). Kalau itu ikut di-deny, akun yang sama tidak
    # akan bisa lagi menghapus entri deny ini di kemudian hari - self
    # lockout permanen. "Modify" tetap memblokir baca/tulis/hapus isi
    # folder, tapi tidak memblokir hak mengubah izin, sehingga folder
    # selalu bisa dibuka kunci lagi lewat aplikasi ini.
    result = subprocess.run(
        ["icacls", path, "/deny", f"{user}:(OI)(CI)M"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "icacls gagal").strip())


def unlock_folder_access(path: str):
    if not IS_WINDOWS:
        raise RuntimeError("Fitur ini hanya berjalan di Windows.")
    user = CURRENT_USER or os.getlogin()
    result = subprocess.run(
        ["icacls", path, "/remove:d", user],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "icacls gagal").strip())


# ---------------------------------------------------------------------------
# Riwayat akses folder/file (baca dari data yang sudah dicatat Windows)
# ---------------------------------------------------------------------------

def get_recent_items():
    results = []
    if not IS_WINDOWS:
        return results
    recent_dir = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Recent")
    if not os.path.isdir(recent_dir) or not HAS_WIN32COM:
        return results
    shell = win32com.client.Dispatch("WScript.Shell")
    for lnk_path in glob.glob(os.path.join(recent_dir, "*.lnk")):
        try:
            shortcut = shell.CreateShortCut(lnk_path)
            target = shortcut.TargetPath
            if not target:
                continue
            mtime = os.path.getmtime(lnk_path)
            results.append(
                {
                    "name": os.path.basename(target.rstrip("\\/")) or target,
                    "path": target,
                    "is_folder": os.path.isdir(target),
                    "time": datetime.fromtimestamp(mtime),
                    "source": "Recent Items",
                }
            )
        except Exception:
            continue
    return results


def _extract_readable_utf16(data: bytes, min_len=4):
    pattern = re.compile(rb"(?:[\x20-\x7e]\x00){%d,}" % min_len)
    found = []
    for m in pattern.finditer(data):
        try:
            text = m.group(0).decode("utf-16-le", errors="ignore").strip()
            if text:
                found.append(text)
        except Exception:
            continue
    return found


def get_recent_folders_registry():
    results = []
    if not IS_WINDOWS or winreg is None:
        return results
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\RecentDocs\Folder"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            i = 0
            while True:
                try:
                    name, value, vtype = winreg.EnumValue(key, i)
                except OSError:
                    break
                i += 1
                if name == "MRUListEx" or not isinstance(value, (bytes, bytearray)):
                    continue
                strings = _extract_readable_utf16(bytes(value))
                if not strings:
                    continue
                best_guess = max(strings, key=len)
                results.append(
                    {
                        "name": best_guess,
                        "path": best_guess,
                        "is_folder": True,
                        "time": None,
                        "source": "Registry (MRU, urutan saja)",
                    }
                )
    except FileNotFoundError:
        pass
    except OSError:
        pass
    return results


def get_folder_access_history():
    items = get_recent_items() + get_recent_folders_registry()
    items.sort(key=lambda x: x["time"] or datetime.min, reverse=True)
    return items


# ---------------------------------------------------------------------------
# Riwayat Lengkap (Windows Object Access Auditing + Security Event Log)
# ---------------------------------------------------------------------------
#
# Berbeda dari riwayat ringan di atas, mode ini benar-benar mencatat SETIAP
# percobaan akses (baca/tulis/hapus, berhasil/ditolak) ke folder yang
# diaudit - termasuk lewat Command Prompt/PowerShell/aplikasi apa pun.
# Konsekuensinya: butuh hak Administrator, harus diaktifkan manual per
# folder, dan bisa menghasilkan banyak entri log kalau folder sering
# diakses.

def is_admin() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def enable_object_access_audit_policy():
    """Aktifkan kategori audit 'File System' secara sistem (sekali saja,
    berlaku untuk seluruh komputer). Butuh Administrator."""
    result = subprocess.run(
        ["auditpol", "/set", "/subcategory:File System", "/success:enable", "/failure:enable"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "auditpol gagal").strip())


def set_folder_audit(path: str, enable: bool):
    """Pasang/lepas SACL audit pada folder tertentu untuk grup Everyone,
    mencatat baca/tulis/hapus, sukses maupun gagal."""
    if enable:
        args = ["icacls", path, "/setaudit", "Everyone:(OI)(CI)(S,F)(RD,WD,DE)"]
    else:
        args = ["icacls", path, "/removeaudit", "Everyone"]
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "icacls /setaudit gagal").strip())


def get_audit_events(limit=300):
    """Baca event Object Access (Event ID 4663) dari Security Event Log."""
    if not IS_WINDOWS:
        return []
    cmd = [
        "wevtutil", "qe", "Security",
        "/q:*[System[(EventID=4663)]]",
        "/f:RenderedXml", f"/c:{limit}", "/rd:true",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, errors="ignore")
    if result.returncode != 0:
        raise RuntimeError(
            (result.stderr or result.stdout or t("fb_audit_read_fail")).strip()
            + t("fb_audit_need_admin")
        )

    xml_text = "<Events>" + result.stdout.replace('<?xml version="1.0" encoding="UTF-8"?>', "") + "</Events>"
    events = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return events

    ns = {"e": "http://schemas.microsoft.com/win/2004/08/events/event"}
    for ev in root.findall("e:Event", ns):
        time_el = ev.find(".//e:TimeCreated", ns)
        entry = {"time": time_el.get("SystemTime") if time_el is not None else "-"}
        for d in ev.findall(".//e:EventData/e:Data", ns):
            name = d.get("Name")
            if name:
                entry[name] = (d.text or "").strip()
        events.append(entry)
    return events


# ---------------------------------------------------------------------------
# Util UI
# ---------------------------------------------------------------------------

def center_window(win, width, height):
    win.update_idletasks()
    screen_w = win.winfo_screenwidth()
    screen_h = win.winfo_screenheight()
    x = (screen_w - width) // 2
    y = (screen_h - height) // 2
    win.geometry(f"{width}x{height}+{x}+{y}")


def status_text(entry, tr=None):
    t = tr if tr else (lambda k: TRANSLATIONS["id"][k])
    hide_part = t("st_hidden") if entry.get("hidden") else t("st_visible")
    lock_part = t("st_locked") if entry.get("locked") else t("st_unlocked")
    enc_part = t("st_encrypted") if entry.get("encrypted") else t("st_not_encrypted")
    return hide_part, lock_part, enc_part


# ---------------------------------------------------------------------------
# Aplikasi utama
# ---------------------------------------------------------------------------

def AppFont(size=13, weight="normal", slant="roman"):
    """Font konsisten untuk seluruh aplikasi - Segoe UI (font sistem
    Windows bawaan, terlihat profesional & senada dengan widget ttk)."""
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight, slant=slant)


class ValcanumApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Valcanum")
        self.config_data = load_config()
        set_current_language(self.config_data.get("language", "id"))
        self.checked_paths = set()
        self._hello_available = None
        self.paths_in_progress = set()  # folder yang sedang diproses aksi apa pun - dilewati Auto Lock
        self.current_view_key = "folders"
        self._active_display_name_override = None  # nama yang ditampilkan di dropdown saat masuk decoy vault

        ctk.set_appearance_mode(self.config_data.get("theme", "System"))

        WIDTH, HEIGHT = 1060, 700
        self.geometry(f"{WIDTH}x{HEIGHT}")
        self.minsize(WIDTH, HEIGHT)
        center_window(self, WIDTH, HEIGHT)

        if not self.get_active_vault().get("password_hash"):
            self.first_run_setup()

        self.build_ui()
        self.apply_treeview_style()
        self.refresh_list()
        log_event(self.config_data, "Aplikasi dibuka")
        self.after(300, self._warn_duplicate_folders)

        # -- Auto Lock: mulai monitor idle, fokus, dan status lock (polling aman) --
        self.bind("<FocusOut>", self._on_focus_out)
        self._last_lock_state = False
        self._poll_idle()
        self.protect_window(self)

    # -- screenshot/screen-recording protection ------------------------------
    def protect_window(self, window):
        """Terapkan proteksi capture ke `window` KALAU toggle-nya aktif.
        Aman dipanggil untuk window mana pun (main window atau Toplevel) -
        tidak melakukan apa-apa kalau proteksi nonaktif atau bukan Windows."""
        if not self.config_data.get("screenshot_protection_enabled"):
            return
        try:
            hwnd = window.winfo_id()
            set_window_capture_protection(hwnd, True)
        except Exception:
            pass

    def _toggle_screenshot_protection(self):
        enabled = self.screenshot_protection_switch_var.get()
        self.config_data["screenshot_protection_enabled"] = enabled
        save_config(self.config_data)
        log_event(self.config_data, f"Screenshot Protection {'diaktifkan' if enabled else 'dinonaktifkan'}")
        # Terapkan/lepas langsung dari jendela utama tanpa perlu restart
        try:
            hwnd = self.winfo_id()
            set_window_capture_protection(hwnd, enabled)
        except Exception:
            pass

    # -- clipboard protection -------------------------------------------------
    def copy_sensitive_to_clipboard(self, text: str):
        """Salin teks sensitif ke clipboard. Kalau Clipboard Protection aktif:
        pakai format khusus supaya dikecualikan dari Clipboard History/Cloud
        Sync Windows, dan jadwalkan penghapusan otomatis setelah beberapa detik."""
        protected = self.config_data.get("clipboard_protection_enabled", True)
        ok = False
        if protected and IS_WINDOWS:
            ok = copy_to_clipboard_protected(text, exclude_from_history=True)
        if not ok:
            try:
                self.clipboard_clear()
                self.clipboard_append(text)
            except Exception:
                pass
        if protected:
            seconds = self.config_data.get("clipboard_auto_clear_seconds", 30)
            self._schedule_clipboard_clear(text, seconds * 1000)

    def _schedule_clipboard_clear(self, expected_text: str, delay_ms: int):
        def clear_if_unchanged():
            try:
                current = self.clipboard_get()
            except Exception:
                current = None
            if current == expected_text:
                try:
                    self.clipboard_clear()
                except Exception:
                    pass
        self.after(delay_ms, clear_if_unchanged)

    def _toggle_clipboard_protection(self):
        enabled = self.clipboard_protection_switch_var.get()
        self.config_data["clipboard_protection_enabled"] = enabled
        save_config(self.config_data)
        log_event(self.config_data, f"Clipboard Protection {'diaktifkan' if enabled else 'dinonaktifkan'}")

    def open_clipboard_protection_settings(self):
        box = ctk.CTkToplevel(self)
        box.title(self.tr("cb_dialog_title"))
        W, H = 380, 220
        box.geometry(f"{W}x{H}")
        center_window(box, W, H)
        box.transient(self)
        box.grab_set()
        box.resizable(False, False)
        self.protect_window(box)

        ctk.CTkLabel(
            box, text=self.tr("cb_prompt"),
            wraplength=340, justify="left",
        ).pack(padx=20, pady=(20, 10))

        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(pady=5)
        seconds_entry = ctk.CTkEntry(row, width=80)
        seconds_entry.insert(0, str(self.config_data.get("clipboard_auto_clear_seconds", 30)))
        seconds_entry.pack(side="left", padx=5)
        ctk.CTkLabel(row, text=self.tr("cb_seconds_unit")).pack(side="left")

        def save():
            try:
                seconds = int(seconds_entry.get())
                if seconds < 5:
                    raise ValueError
            except ValueError:
                messagebox.showerror(self.tr("msg_error"), self.tr("cb_err"), parent=box)
                return
            self.config_data["clipboard_auto_clear_seconds"] = seconds
            save_config(self.config_data)
            log_event(self.config_data, f"Durasi auto-clear clipboard diubah jadi {seconds} detik")
            box.destroy()

        ctk.CTkButton(box, text=self.tr("btn_save"), command=save).pack(pady=15)

    # -- bahasa (i18n) --------------------------------------------------------
    def tr(self, key: str) -> str:
        lang = self.config_data.get("language", "id")
        return TRANSLATIONS.get(lang, TRANSLATIONS["id"]).get(key, TRANSLATIONS["id"].get(key, key))

    def on_language_change(self, value):
        lang_code = "en" if value == "English" else "id"
        if lang_code == self.config_data.get("language", "id"):
            return
        self.config_data["language"] = lang_code
        set_current_language(lang_code)
        save_config(self.config_data)
        self.rebuild_ui()

    def on_color_theme_change(self, label):
        key = getattr(self, "_color_theme_key_by_label", {}).get(label)
        if not key or key == self.config_data.get("color_theme", "ocean-blue"):
            return
        self.config_data["color_theme"] = key
        save_config(self.config_data)
        apply_color_theme(key)
        log_event(self.config_data, f"Tema warna diganti jadi: {THEME_PRESETS[key]['label']}")
        self.rebuild_ui()

    def rebuild_ui(self):
        """Bangun ulang seluruh UI dari nol - dipakai saat bahasa diganti,
        karena teks widget CTk tidak otomatis berubah sendiri."""
        active_view = getattr(self, "current_view_key", "folders")
        for widget in self.winfo_children():
            widget.destroy()
        self.build_ui()
        self.apply_treeview_style()
        self.refresh_list()
        self.show_view(active_view)

    # -- manajemen vault -----------------------------------------------------
    def get_active_vault(self) -> dict:
        return self.config_data["vaults"][self.config_data["active_vault"]]

    def hello_available(self) -> bool:
        if self._hello_available is None:
            self._hello_available = windows_hello_available()
        return self._hello_available

    def _toggle_windows_hello(self):
        vault = self.get_active_vault()
        vault["windows_hello_enabled"] = self.hello_switch_var.get()
        save_config(self.config_data)
        log_event(
            self.config_data,
            f"Windows Hello vault '{vault.get('name')}' {'diaktifkan' if vault['windows_hello_enabled'] else 'dinonaktifkan'}",
        )

    def switch_vault(self, vault_id: str, display_name_override: str = None):
        if vault_id == self.config_data.get("active_vault") and display_name_override == self._active_display_name_override:
            return
        self.config_data["active_vault"] = vault_id
        self._active_display_name_override = display_name_override
        save_config(self.config_data)
        self.checked_paths = set()
        shown_name = display_name_override or self.get_active_vault().get("name")
        log_event(self.config_data, f"Berpindah ke vault: {shown_name}")
        self._refresh_vault_switcher()
        self.refresh_list()
        if hasattr(self, "views"):
            self._build_dashboard_view(self.views["dashboard"])
            self._build_settings_view_refresh()
            self._build_encryption_view(self.views["encryption"])

    def open_create_vault_dialog(self):
        box = ctk.CTkToplevel(self)
        box.title(self.tr("vault_new_title"))
        W, H = 380, 260
        box.geometry(f"{W}x{H}")
        center_window(box, W, H)
        box.transient(self)
        box.grab_set()
        box.resizable(False, False)

        ctk.CTkLabel(box, text=self.tr("vault_name_new_label")).pack(padx=20, pady=(20, 5), anchor="w")
        name_entry = ctk.CTkEntry(box, width=320, placeholder_text=self.tr("vault_name_placeholder"))
        name_entry.pack(padx=20, pady=4)

        error_var = tk.StringVar(value="")
        ctk.CTkLabel(box, textvariable=error_var, text_color="#e05555", wraplength=340).pack(pady=(6, 0))

        def create():
            name = name_entry.get().strip()
            if not name:
                error_var.set(self.tr("vault_err_empty"))
                return
            vault_id = secrets.token_hex(4)
            self.config_data["vaults"][vault_id] = new_vault_dict(name)
            save_config(self.config_data)
            box.destroy()
            # minta password master untuk vault baru sebelum dipakai
            pw = self.ask_password_dialog(
                self.tr("vault_pw_title").format(name=name), self.tr("vault_pw_prompt"),
                confirm=True,
            )
            if pw:
                set_master_password(self.config_data["vaults"][vault_id], pw)
                save_config(self.config_data)
            self.switch_vault(vault_id)

        ctk.CTkButton(box, text=self.tr("btn_create_vault"), command=create).pack(pady=15)

    def open_rename_vault_dialog(self):
        vault = self.get_active_vault()
        box = ctk.CTkToplevel(self)
        box.title(self.tr("vault_rename_title"))
        W, H = 380, 200
        box.geometry(f"{W}x{H}")
        center_window(box, W, H)
        box.transient(self)
        box.grab_set()
        box.resizable(False, False)

        ctk.CTkLabel(box, text=self.tr("vault_name_label")).pack(padx=20, pady=(20, 5), anchor="w")
        name_entry = ctk.CTkEntry(box, width=320)
        name_entry.insert(0, vault.get("name", ""))
        name_entry.pack(padx=20, pady=4)

        def save():
            name = name_entry.get().strip()
            if not name:
                return
            vault["name"] = name
            save_config(self.config_data)
            self._refresh_vault_switcher()
            box.destroy()

        ctk.CTkButton(box, text=self.tr("btn_save"), command=save).pack(pady=15)

    def delete_active_vault(self):
        visible_count = sum(1 for v in self.config_data["vaults"].values() if not v.get("is_decoy"))
        if visible_count <= 1:
            messagebox.showwarning(self.tr("msg_info"), self.tr("dv_last"))
            return
        vault = self.get_active_vault()
        if not self.ask_master_password(self.tr("verify_vault_title").format(name=vault.get('name'))):
            return
        linked_decoy_id = vault.get("decoy_vault_id")
        extra_warning = self.tr("dv_decoy_warn") if linked_decoy_id else ""
        if not messagebox.askyesno(
            self.tr("msg_confirm"), self.tr("dv_confirm").format(name=vault.get('name')) + extra_warning,
        ):
            return
        vault_id = self.config_data["active_vault"]
        vault_name = vault.get("name")
        if linked_decoy_id and linked_decoy_id in self.config_data["vaults"]:
            del self.config_data["vaults"][linked_decoy_id]
        if vault.get("is_decoy"):  # kalau yang dihapus justru decoy-nya sendiri, bersihkan tautan di vault depan
            for v in self.config_data["vaults"].values():
                if v.get("decoy_vault_id") == vault_id:
                    v["decoy_vault_id"] = None
        del self.config_data["vaults"][vault_id]
        visible_ids = [vid for vid, v in self.config_data["vaults"].items() if not v.get("is_decoy")]
        self.config_data["active_vault"] = visible_ids[0] if visible_ids else next(iter(self.config_data["vaults"]))
        self._active_display_name_override = None
        save_config(self.config_data)
        log_event(self.config_data, f"Vault dihapus dari daftar: {vault_name}")
        self.switch_vault(self.config_data["active_vault"])

    def _refresh_vault_switcher(self):
        visible = {vid: v for vid, v in self.config_data["vaults"].items() if not v.get("is_decoy")}
        names = [v["name"] for v in visible.values()]
        ids = list(visible.keys())
        self._vault_id_by_name = dict(zip(names, ids))
        self.vault_menu.configure(values=names)
        display_name = self._active_display_name_override or self.get_active_vault().get("name")
        self.vault_menu.set(display_name)

    def _on_vault_menu_select(self, name):
        vault_id = self._vault_id_by_name.get(name)
        if not vault_id:
            return
        vault = self.config_data["vaults"][vault_id]
        if vault.get("decoy_vault_id"):
            self._enter_vault_with_decoy_check(vault_id, name)
        else:
            self.switch_vault(vault_id)

    def _enter_vault_with_decoy_check(self, front_vault_id: str, front_name: str):
        """Vault ini punya Decoy Vault tertaut - minta password, lalu tentukan
        mana yang dibuka berdasarkan password mana yang cocok. Hanya menerima
        password master penuh (bukan PIN), supaya lebih pasti."""
        front_vault = self.config_data["vaults"][front_vault_id]
        pw = self.ask_password_dialog(
            self.tr("enter_vault_title").format(name=front_name),
            self.tr("enter_vault_prompt").format(name=front_name),
        )
        if pw is None:
            self._refresh_vault_switcher()  # kembalikan tampilan dropdown kalau dibatalkan
            return
        if verify_password(front_vault, pw):
            self.switch_vault(front_vault_id)
            return
        decoy_id = front_vault.get("decoy_vault_id")
        if decoy_id and decoy_id in self.config_data["vaults"]:
            decoy_vault = self.config_data["vaults"][decoy_id]
            if verify_password(decoy_vault, pw):
                self.switch_vault(decoy_id, display_name_override=front_name)
                return
        messagebox.showerror(self.tr("msg_error"), self.tr("wrong_password"))
        log_event(self.config_data, "Percobaan password salah saat membuka vault")
        self._refresh_vault_switcher()

    def _build_settings_view_refresh(self):
        for w in self.views["settings"].winfo_children():
            w.destroy()
        self._build_settings_view(self.views["settings"])

    # -- dialog password bertema (menggantikan simpledialog polos) ---------
    def ask_password_dialog(self, title, prompt, confirm=False, show_forgot_link=False):
        """Dialog input password ala CustomTkinter yang ikut tema Light/Dark.
        Kalau confirm=True, ada kolom ulangi password + validasi panjang
        minimal & kecocokan. Kalau show_forgot_link=True, ada tautan "Lupa
        password?" yang membuka alur recovery key. Mengembalikan password
        (str) atau None kalau dibatalkan."""
        box = ctk.CTkToplevel(self)
        box.title(title)
        H = (260 if confirm else 190) + (30 if show_forgot_link else 0)
        W = 380
        box.geometry(f"{W}x{H}")
        center_window(box, W, H)
        box.transient(self)
        box.grab_set()
        box.resizable(False, False)
        self.protect_window(box)

        result = {"value": None}

        ctk.CTkLabel(box, text=prompt, wraplength=340, justify="left").pack(padx=20, pady=(20, 8))
        entry1 = ctk.CTkEntry(box, show="*", width=300, placeholder_text=self.tr("pw_placeholder"))
        entry1.pack(padx=20, pady=4)
        entry1.focus_set()

        entry2 = None
        if confirm:
            entry2 = ctk.CTkEntry(box, show="*", width=300, placeholder_text=self.tr("pw_placeholder_repeat"))
            entry2.pack(padx=20, pady=4)

        error_var = tk.StringVar(value="")
        ctk.CTkLabel(box, textvariable=error_var, text_color="#e05555", wraplength=340).pack(pady=(6, 0))

        def submit(event=None):
            pw1 = entry1.get()
            if not pw1:
                error_var.set(self.tr("pw_err_empty"))
                return
            if confirm:
                if len(pw1) < 4:
                    error_var.set(self.tr("pw_err_short"))
                    return
                if pw1 != entry2.get():
                    error_var.set(self.tr("pw_err_mismatch"))
                    return
            result["value"] = pw1
            box.destroy()

        def cancel():
            box.destroy()

        def forgot():
            box.destroy()
            self.after(50, self.open_recovery_flow)

        entry1.bind("<Return>", submit)
        if entry2:
            entry2.bind("<Return>", submit)

        if show_forgot_link:
            ctk.CTkButton(
                box, text=self.tr("pw_forgot_link"), fg_color="transparent",
                text_color=("#1f6aa5", "#4da3ff"), hover_color=("gray90", "gray20"),
                command=forgot,
            ).pack(pady=(4, 0))

        btn_frame = ctk.CTkFrame(box, fg_color="transparent")
        btn_frame.pack(pady=15)
        ctk.CTkButton(btn_frame, text=self.tr("btn_ok"), command=submit, width=100).pack(side="left", padx=5)
        ctk.CTkButton(
            btn_frame, text=self.tr("btn_cancel"), command=cancel, width=100,
            fg_color="gray40", hover_color="gray30",
        ).pack(side="left", padx=5)

        box.protocol("WM_DELETE_WINDOW", cancel)
        box.wait_window()
        return result["value"]

    # -- setup password pertama kali -------------------------------------
    def first_run_setup(self):
        messagebox.showinfo(self.tr("welcome_title"), self.tr("welcome_body"))
        pw = self.ask_password_dialog(
            self.tr("firstpw_title"), self.tr("firstpw_prompt"), confirm=True
        )
        if pw is None:
            sys.exit(0)
        set_master_password(self.get_active_vault(), pw)
        save_config(self.config_data)
        log_event(self.config_data, "Password master dibuat")
        messagebox.showinfo(self.tr("msg_success"), self.tr("firstpw_done"))

        if messagebox.askyesno(self.tr("rk_offer_title"), self.tr("rk_offer_body")):
            self.open_generate_recovery_key()

    # -- UI ---------------------------------------------------------------
    def build_ui(self):
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=1)

        # -- sidebar --
        sidebar_kwargs = {"width": 210, "corner_radius": 0}
        if SIDEBAR_BG:
            sidebar_kwargs["fg_color"] = SIDEBAR_BG
        sidebar = ctk.CTkFrame(self, **sidebar_kwargs)
        sidebar.grid(row=0, column=0, sticky="nsw")
        sidebar.grid_propagate(False)

        # Dibungkus scrollable frame supaya kalau jendela terlalu pendek untuk
        # menampung semua isi sidebar (brand + vault switcher + navigasi +
        # bahasa + tema), bagian bawah (Bahasa/Tema) tetap bisa dijangkau
        # lewat scroll - tidak akan pernah "ketutup" tanpa cara melihatnya lagi.
        sidebar_scroll = ctk.CTkScrollableFrame(sidebar, fg_color="transparent", width=188)
        sidebar_scroll.pack(fill="both", expand=True)

        brand_row = ctk.CTkFrame(sidebar_scroll, fg_color="transparent")
        brand_row.pack(padx=6, pady=(10, 4), anchor="w", fill="x")
        ctk.CTkLabel(brand_row, text="🗄", font=AppFont(size=24)).pack(side="left", padx=(0, 8))
        title_col = ctk.CTkFrame(brand_row, fg_color="transparent")
        title_col.pack(side="left")
        ctk.CTkLabel(title_col, text="Valcanum", font=AppFont(size=20, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(title_col, text=self.tr("app_tagline"), text_color="#888888", font=AppFont(size=10)).pack(anchor="w")

        ctk.CTkFrame(sidebar_scroll, height=1, fg_color=("gray80", "gray25")).pack(fill="x", padx=4, pady=(16, 14))

        ctk.CTkLabel(sidebar_scroll, text=self.tr("vault_active"), text_color="#888888", font=AppFont(size=10, weight="bold")).pack(padx=6, anchor="w")
        self.vault_menu = ctk.CTkOptionMenu(sidebar_scroll, values=[""], command=self._on_vault_menu_select, width=170, corner_radius=8)
        self.vault_menu.pack(padx=1, pady=(4, 6))
        vault_btn_row = ctk.CTkFrame(sidebar_scroll, fg_color="transparent")
        vault_btn_row.pack(padx=1, pady=(0, 18))
        ctk.CTkButton(vault_btn_row, text=self.tr("btn_add_vault"), width=80, height=26, corner_radius=8, command=self.open_create_vault_dialog).pack(side="left", padx=(0, 4))
        ctk.CTkButton(vault_btn_row, text=self.tr("btn_rename_vault"), width=86, height=26, corner_radius=8, fg_color="gray40", hover_color="gray30", command=self.open_rename_vault_dialog).pack(side="left")
        self._refresh_vault_switcher()

        self.nav_buttons = {}
        nav_items = [
            ("folders", "📁", self.tr("nav_folders")),
            ("encryption", "🔐", self.tr("nav_encryption")),
            ("dashboard", "📊", self.tr("nav_dashboard")),
            ("activity", "🛡", self.tr("nav_activity")),
            ("settings", "⚙", self.tr("nav_settings")),
            ("about", "ℹ", self.tr("nav_about")),
        ]
        for key, icon, label in nav_items:
            btn = ctk.CTkButton(
                sidebar_scroll, text=f"{icon}   {label}", anchor="w", width=180, height=38,
                corner_radius=10, fg_color="transparent",
                text_color=("gray10", "gray90"),
                font=AppFont(size=13),
                command=lambda k=key: self.show_view(k),
            )
            btn.pack(padx=1, pady=2)
            self.nav_buttons[key] = btn

        ctk.CTkFrame(sidebar_scroll, height=1, fg_color=("gray80", "gray25")).pack(fill="x", padx=4, pady=(16, 14))

        ctk.CTkLabel(sidebar_scroll, text=self.tr("language_label"), text_color="#888888", font=AppFont(size=10, weight="bold")).pack(padx=6, anchor="w")
        self.language_menu = ctk.CTkOptionMenu(
            sidebar_scroll, values=["Indonesia", "English"], command=self.on_language_change, width=170, corner_radius=8,
        )
        self.language_menu.set("English" if self.config_data.get("language", "id") == "en" else "Indonesia")
        self.language_menu.pack(padx=1, pady=(4, 10))

        ctk.CTkLabel(sidebar_scroll, text=self.tr("theme_label"), text_color="#888888", font=AppFont(size=10, weight="bold")).pack(padx=6, anchor="w")
        self.theme_menu = ctk.CTkOptionMenu(
            sidebar_scroll, values=["System", "Light", "Dark"], command=self.on_theme_change, width=170, corner_radius=8,
        )
        self.theme_menu.set(self.config_data.get("theme", "System"))
        self.theme_menu.pack(padx=1, pady=(4, 14))

        # -- area konten (4 view ditumpuk, ditukar lewat show_view) --
        content_container = ctk.CTkFrame(self, fg_color="transparent")
        content_container.grid(row=0, column=1, sticky="nsew")
        content_container.grid_rowconfigure(0, weight=1)
        content_container.grid_columnconfigure(0, weight=1)

        self.views = {}
        for key, _, _ in nav_items:
            frame = ctk.CTkFrame(content_container, fg_color="transparent")
            frame.grid(row=0, column=0, sticky="nsew")
            self.views[key] = frame

        self._build_folders_view(self.views["folders"])
        self._build_encryption_view(self.views["encryption"])
        self._build_dashboard_view(self.views["dashboard"])
        self._build_activity_view(self.views["activity"])
        self._build_settings_view(self.views["settings"])
        self._build_about_view(self.views["about"])

        self.show_view("folders")

    def show_view(self, key):
        self.current_view_key = key
        self.views[key].tkraise()
        for k, btn in self.nav_buttons.items():
            if k == key:
                btn.configure(fg_color=ACCENT_SOFT, text_color=ACCENT)
            else:
                btn.configure(fg_color="transparent", text_color=("gray10", "gray90"))
        if key == "dashboard":
            self._build_dashboard_view(self.views["dashboard"])
        elif key == "activity":
            self.refresh_activity_log()
        elif key == "encryption":
            self._build_encryption_view(self.views["encryption"])

    # -- view: daftar folder + aksi -----------------------------------------
    def _build_folders_view(self, parent):
        parent.grid_rowconfigure(1, weight=1)
        parent.grid_columnconfigure(0, weight=1)

        toolbar = ctk.CTkFrame(parent, fg_color="transparent")
        toolbar.grid(row=0, column=0, sticky="ew", padx=24, pady=(24, 12))
        title_row = ctk.CTkFrame(toolbar, fg_color="transparent")
        title_row.pack(fill="x")
        ctk.CTkLabel(title_row, text="📁", font=AppFont(size=20)).pack(side="left", padx=(0, 8))
        ctk.CTkLabel(title_row, text=self.tr("folders_title"), font=AppFont(size=20, weight="bold")).pack(side="left")
        ctk.CTkButton(title_row, text=self.tr("btn_select_all"), width=110, corner_radius=8, command=self.select_all).pack(side="right", padx=(6, 0))
        ctk.CTkButton(
            title_row, text=self.tr("btn_deselect_all"), width=130, corner_radius=8, fg_color="gray40", hover_color="gray30",
            command=self.deselect_all,
        ).pack(side="right")

        btn_row = ctk.CTkFrame(toolbar, fg_color="transparent")
        btn_row.pack(fill="x", pady=(10, 0))
        ctk.CTkButton(btn_row, text=self.tr("btn_add_folder"), width=150, corner_radius=8, command=self.open_add_dialog).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            btn_row, text=self.tr("btn_remove_folder"), width=150, corner_radius=8, fg_color="#8a3b3b", hover_color="#6e2f2f",
            command=self.remove_selected,
        ).pack(side="left")

        list_frame = ctk.CTkFrame(parent, corner_radius=CARD_RADIUS)
        list_frame.grid(row=1, column=0, sticky="nsew", padx=24, pady=(0, 12))

        tree_container = ctk.CTkFrame(list_frame, fg_color="transparent")
        tree_container.pack(fill="both", expand=True, padx=12, pady=12)

        columns = ("check", "path", "hidden", "locked", "encrypted")
        self.tree = ttk.Treeview(tree_container, columns=columns, show="headings", selectmode="none", height=10)
        self.tree.heading("check", text="✓")
        self.tree.heading("path", text=self.tr("col_folder"))
        self.tree.heading("hidden", text=self.tr("col_display_status"))
        self.tree.heading("locked", text=self.tr("col_lock_status"))
        self.tree.heading("encrypted", text=self.tr("col_encryption_status"))
        self.tree.column("check", width=40, anchor="center")
        self.tree.column("path", width=260)
        self.tree.column("hidden", width=120, anchor="center")
        self.tree.column("locked", width=120, anchor="center")
        self.tree.column("encrypted", width=140, anchor="center")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Button-1>", self.on_tree_click)

        sb = ttk.Scrollbar(tree_container, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)

        # -- tombol aksi --
        action_frame = ctk.CTkFrame(parent, corner_radius=CARD_RADIUS)
        action_frame.grid(row=2, column=0, sticky="ew", padx=24, pady=(0, 24))

        visibility_box = ctk.CTkFrame(action_frame, fg_color="transparent")
        visibility_box.pack(side="left", expand=True, fill="both", padx=16, pady=14)
        ctk.CTkLabel(visibility_box, text=self.tr("section_hide"), font=AppFont(size=12, weight="bold")).pack(anchor="w")
        ctk.CTkButton(visibility_box, text=self.tr("btn_hide"), width=220, corner_radius=8, command=lambda: self.action_hide(True)).pack(fill="x", pady=(8, 4))
        ctk.CTkButton(visibility_box, text=self.tr("btn_show"), width=220, corner_radius=8, command=lambda: self.action_hide(False)).pack(fill="x")

        sep1 = ttk.Separator(action_frame, orient="vertical")
        sep1.pack(side="left", fill="y", pady=14)

        lock_box = ctk.CTkFrame(action_frame, fg_color="transparent")
        lock_box.pack(side="left", expand=True, fill="both", padx=16, pady=14)
        ctk.CTkLabel(lock_box, text=self.tr("section_lock"), font=AppFont(size=12, weight="bold")).pack(anchor="w")
        ctk.CTkButton(lock_box, text=self.tr("btn_lock"), width=220, corner_radius=8, command=lambda: self.action_lock(True)).pack(fill="x", pady=(8, 4))
        ctk.CTkButton(lock_box, text=self.tr("btn_unlock"), width=220, corner_radius=8, command=lambda: self.action_lock(False)).pack(fill="x")

        sep2 = ttk.Separator(action_frame, orient="vertical")
        sep2.pack(side="left", fill="y", pady=14)

        combo_box = ctk.CTkFrame(action_frame, fg_color="transparent")
        combo_box.pack(side="left", expand=True, fill="both", padx=16, pady=14)
        ctk.CTkLabel(combo_box, text=self.tr("section_combo"), font=AppFont(size=12, weight="bold")).pack(anchor="w")
        ctk.CTkButton(combo_box, text=self.tr("btn_lock_hide"), width=220, corner_radius=8, command=self.action_lock_and_hide).pack(fill="x", pady=(8, 4))
        ctk.CTkButton(combo_box, text=self.tr("btn_unlock_show"), width=220, corner_radius=8, command=self.action_unlock_and_unhide).pack(fill="x")

    # -- view: pengaturan -----------------------------------------------------
    # -- view: Mode Encryption (menu terpisah dari Sembunyikan/Kunci) --------
    def _build_encryption_view(self, parent):
        for w in parent.winfo_children():
            w.destroy()

        av = self.get_active_vault()

        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.pack(fill="x", padx=28, pady=(24, 6))
        ctk.CTkLabel(header, text=self.tr("encryption_title"), font=AppFont(size=20, weight="bold")).pack(side="left")

        if not HAS_CRYPTO:
            ctk.CTkLabel(
                parent,
                text=self.tr("encryption_not_installed"),
                text_color="#c0392b", justify="left",
            ).pack(anchor="w", padx=25, pady=20)
            return

        ctk.CTkLabel(
            parent,
            text=self.tr("encryption_intro"),
            text_color="#888888", wraplength=680, justify="left",
        ).pack(anchor="w", padx=25, pady=(0, 10))
        ctk.CTkLabel(
            parent,
            text=self.tr("encryption_warning"),
            text_color="#c0392b", wraplength=680, justify="left",
        ).pack(anchor="w", padx=25, pady=(0, 15))

        folders = av.get("folders", [])
        list_box = ctk.CTkScrollableFrame(parent, height=260)
        list_box.pack(fill="both", expand=True, padx=25, pady=(0, 10))

        if not folders:
            ctk.CTkLabel(list_box, text=self.tr("encryption_no_folders"), text_color="#888888").pack(anchor="w", pady=10)
        else:
            ctk.CTkLabel(
                list_box, text=self.tr("encryption_hint"),
                text_color="#888888", wraplength=640, justify="left",
            ).pack(anchor="w", pady=(0, 8))
            for entry in folders:
                row = ctk.CTkFrame(list_box, fg_color="transparent")
                row.pack(fill="x", pady=2)
                name = os.path.basename(entry["path"].rstrip("\\/")) or entry["path"]
                status = self.tr("st_encrypted") if entry.get("encrypted") else self.tr("st_not_encrypted")

                var = tk.BooleanVar(value=entry["path"] in self.checked_paths)

                def on_toggle(path=entry["path"], var=var):
                    if var.get():
                        self.checked_paths.add(path)
                    else:
                        self.checked_paths.discard(path)
                    if hasattr(self, "tree"):
                        self.tree.set(path, "check", "☑" if var.get() else "☐")

                ctk.CTkCheckBox(row, text=name, variable=var, command=on_toggle, width=320).pack(side="left")
                ctk.CTkLabel(row, text=status, anchor="w").pack(side="left", padx=(10, 0))

        btn_row = ctk.CTkFrame(parent, fg_color="transparent")
        btn_row.pack(fill="x", padx=25, pady=(0, 20))
        ctk.CTkButton(btn_row, text=self.tr("btn_encrypt_selected"), width=220, command=self.action_encrypt).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            btn_row, text=self.tr("btn_decrypt_selected"), width=220, fg_color="gray40", hover_color="gray30",
            command=self.action_decrypt,
        ).pack(side="left")

    def ask_master_password_for_encryption(self, title: str):
        """Khusus untuk operasi enkripsi/dekripsi: WAJIB password master penuh
        (bukan PIN/Windows Hello), karena passwordnya sendiri dipakai sebagai
        bahan penurunan kunci enkripsi lewat Argon2id - bukan sekadar
        verifikasi ya/tidak. Mengembalikan password (str) atau None."""
        vault = self.get_active_vault()
        pw = self.ask_password_dialog(
            title,
            self.tr("enc_pw_prompt").format(name=vault.get('name')),
        )
        if pw is None:
            return None
        if not verify_password(vault, pw):
            messagebox.showerror(self.tr("msg_error"), self.tr("wrong_password"))
            log_event(self.config_data, "Percobaan password salah (operasi enkripsi)")
            return None
        return pw

    def action_encrypt(self):
        entries = self.get_selected_entries()
        if not entries:
            return
        already_locked = [e["path"] for e in entries if e.get("locked")]
        if already_locked:
            messagebox.showwarning(
                self.tr("msg_info"),
                self.tr("m_locked_first") + "\n".join(already_locked),
            )
            return
        already_encrypted = [e for e in entries if e.get("encrypted")]
        entries = [e for e in entries if not e.get("encrypted")]
        if already_encrypted:
            messagebox.showinfo(
                self.tr("msg_info"),
                self.tr("m_skipped_encrypted").format(n=len(already_encrypted))
                + "\n".join(e["path"] for e in already_encrypted),
            )
        if not entries:
            return

        pw = self.ask_master_password_for_encryption(self.tr("pwt_encrypt"))
        if pw is None:
            return

        def worker(entry):
            success, failed = encrypt_folder(entry["path"], pw)
            if failed:
                raise RuntimeError(self.tr("enc_fail").format(failed=len(failed), total=success + len(failed)))
            entry["encrypted"] = True
            log_event(self.config_data, f"Folder dienkripsi: {entry['path']} ({success} file)")

        self.run_bulk_action(
            entries, worker, self.tr("prog_encrypting"),
            self.tr("v_ok_encrypted"), self.tr("v_fail_encrypted"),
            on_complete=lambda: self._build_encryption_view(self.views["encryption"]),
        )

    def action_decrypt(self):
        entries = self.get_selected_entries()
        if not entries:
            return
        entries = [e for e in entries if e.get("encrypted")]
        if not entries:
            messagebox.showinfo(self.tr("msg_info"), self.tr("m_none_encrypted"))
            return

        pw = self.ask_master_password_for_encryption(self.tr("pwt_decrypt"))
        if pw is None:
            return

        def worker(entry):
            success, failed = decrypt_folder(entry["path"], pw)
            if failed:
                raise RuntimeError(self.tr("dec_fail").format(failed=len(failed), total=success + len(failed)))
            entry["encrypted"] = False
            log_event(self.config_data, f"Folder didekripsi: {entry['path']} ({success} file)")

        self.run_bulk_action(
            entries, worker, self.tr("prog_decrypting"),
            self.tr("v_ok_decrypted"), self.tr("v_fail_decrypted"),
            on_complete=lambda: self._build_encryption_view(self.views["encryption"]),
        )

    def _build_settings_view(self, parent):
        av = self.get_active_vault()
        ctk.CTkLabel(parent, text=self.tr("settings_title"), font=AppFont(size=20, weight="bold")).pack(anchor="w", padx=28, pady=(24, 0))
        ctk.CTkLabel(parent, text=self.tr("settings_active_vault").format(name=av.get("name")), text_color="#888888").pack(anchor="w", padx=25, pady=(0, 15))

        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        def setting_row(title, desc, btn_text, command, danger=False):
            box = ctk.CTkFrame(scroll, corner_radius=CARD_RADIUS)
            box.pack(fill="x", padx=25, pady=6)
            inner = ctk.CTkFrame(box, fg_color="transparent")
            inner.pack(fill="x", padx=15, pady=12)
            text_col = ctk.CTkFrame(inner, fg_color="transparent")
            text_col.pack(side="left", fill="x", expand=True)
            ctk.CTkLabel(text_col, text=title, font=AppFont(size=13, weight="bold"), anchor="w").pack(anchor="w")
            ctk.CTkLabel(text_col, text=desc, text_color="#888888", anchor="w", wraplength=460, justify="left").pack(anchor="w")
            kwargs = {"fg_color": "#8a3b3b", "hover_color": "#6e2f2f"} if danger else {}
            ctk.CTkButton(inner, text=btn_text, width=140, corner_radius=8, command=command, **kwargs).pack(side="right")

        # -- Color Theme / Skin --
        current_theme_key = self.config_data.get("color_theme", "ocean-blue")
        theme_labels = [preset["label"] for preset in THEME_PRESETS.values()]
        self._color_theme_key_by_label = {preset["label"]: key for key, preset in THEME_PRESETS.items()}
        box = ctk.CTkFrame(scroll, corner_radius=CARD_RADIUS)
        box.pack(fill="x", padx=25, pady=6)
        inner = ctk.CTkFrame(box, fg_color="transparent")
        inner.pack(fill="x", padx=15, pady=12)
        text_col = ctk.CTkFrame(inner, fg_color="transparent")
        text_col.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(text_col, text=self.tr("theme_skin_title"), font=AppFont(size=13, weight="bold"), anchor="w").pack(anchor="w")
        ctk.CTkLabel(
            text_col, text=self.tr("theme_skin_desc"),
            text_color="#888888", anchor="w", wraplength=380, justify="left",
        ).pack(anchor="w")
        self.color_theme_menu = ctk.CTkOptionMenu(
            inner, values=theme_labels, command=self.on_color_theme_change, width=170, corner_radius=8,
        )
        self.color_theme_menu.set(THEME_PRESETS.get(current_theme_key, THEME_PRESETS["ocean-blue"])["label"])
        self.color_theme_menu.pack(side="right")

        setting_row(
            self.tr("password_master_title"), self.tr("password_master_desc"),
            self.tr("btn_change_password"), self.change_password,
        )
        setting_row(
            self.tr("pin_title"), self.tr("pin_desc"),
            self.tr("btn_setup_pin"), self.open_pin_settings,
        )

        recovery_created = av.get("recovery_key_created_at")
        recovery_desc = (
            self.tr("recovery_key_desc_created").format(date=recovery_created)
            if recovery_created else
            self.tr("recovery_key_desc_not_created")
        )
        setting_row(
            self.tr("recovery_key_title"), recovery_desc,
            self.tr("btn_recreate") if recovery_created else self.tr("btn_create_now"),
            self.open_generate_recovery_key,
        )

        if av.get("is_decoy"):
            box = ctk.CTkFrame(scroll, corner_radius=CARD_RADIUS)
            box.pack(fill="x", padx=25, pady=6)
            inner = ctk.CTkFrame(box, fg_color="transparent")
            inner.pack(fill="x", padx=15, pady=12)
            ctk.CTkLabel(inner, text=self.tr("decoy_banner_title"), font=AppFont(size=13, weight="bold"), anchor="w").pack(anchor="w")
            ctk.CTkLabel(
                inner, text=self.tr("decoy_banner_desc"),
                text_color="#888888", wraplength=440, justify="left",
            ).pack(anchor="w")
        else:
            decoy_id = av.get("decoy_vault_id")
            if decoy_id and decoy_id in self.config_data.get("vaults", {}):
                setting_row(
                    self.tr("decoy_title"), self.tr("decoy_active_desc"),
                    self.tr("btn_manage"), self.open_manage_decoy_vault,
                )
            else:
                setting_row(
                    self.tr("decoy_title"), self.tr("decoy_inactive_desc"),
                    self.tr("btn_activate"), self.open_setup_decoy_vault,
                )

        # -- Security Key (FIDO2) - BETA --
        if HAS_FIDO2:
            sk_registered = bool(av.get("security_key_credential"))
            sk_desc = self.tr("security_key_registered_desc") if sk_registered else self.tr("security_key_not_registered_desc")
            setting_row(
                self.tr("security_key_title"), sk_desc,
                self.tr("btn_unregister") if sk_registered else self.tr("btn_register_key"),
                self.open_remove_security_key if sk_registered else self.open_register_security_key,
                danger=sk_registered,
            )
        else:
            setting_row(
                self.tr("security_key_title"),
                self.tr("security_key_not_installed_desc"),
                self.tr("btn_info"), lambda: messagebox.showinfo(self.tr("btn_info"), "pip install fido2"),
            )

        # -- Windows Hello: DINONAKTIFKAN SEMENTARA, lihat catatan di kode --
        box = ctk.CTkFrame(scroll, corner_radius=CARD_RADIUS)
        box.pack(fill="x", padx=25, pady=6)
        inner = ctk.CTkFrame(box, fg_color="transparent")
        inner.pack(fill="x", padx=15, pady=12)
        text_col = ctk.CTkFrame(inner, fg_color="transparent")
        text_col.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(
            text_col, text=self.tr("windows_hello_title"),
            font=AppFont(size=13, weight="bold"), anchor="w",
        ).pack(anchor="w")
        ctk.CTkLabel(
            text_col, text=self.tr("windows_hello_desc"),
            text_color="#888888", anchor="w", wraplength=440, justify="left",
        ).pack(anchor="w")
        ctk.CTkSwitch(inner, text="", width=40, state="disabled").pack(side="right")

        setting_row(
            self.tr("access_history_title"), self.tr("access_history_desc"),
            self.tr("btn_open"), self.show_access_history,
        )

        # -- Auto Lock (punya switch on/off, bukan cuma tombol) --
        box = ctk.CTkFrame(scroll, corner_radius=CARD_RADIUS)
        box.pack(fill="x", padx=25, pady=6)
        inner = ctk.CTkFrame(box, fg_color="transparent")
        inner.pack(fill="x", padx=15, pady=12)
        text_col = ctk.CTkFrame(inner, fg_color="transparent")
        text_col.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(text_col, text=self.tr("auto_lock_title"), font=AppFont(size=13, weight="bold"), anchor="w").pack(anchor="w")
        self.auto_lock_desc_var = tk.StringVar()
        ctk.CTkLabel(
            text_col, textvariable=self.auto_lock_desc_var, text_color="#888888",
            anchor="w", wraplength=440, justify="left",
        ).pack(anchor="w")
        self._update_auto_lock_desc()

        btn_col = ctk.CTkFrame(inner, fg_color="transparent")
        btn_col.pack(side="right")
        self.auto_lock_switch_var = tk.BooleanVar(value=self.get_active_vault().get("auto_lock_enabled", False))
        ctk.CTkSwitch(
            btn_col, text="", variable=self.auto_lock_switch_var, command=self._toggle_auto_lock, width=40,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btn_col, text=self.tr("btn_configure"), width=110, command=self.open_auto_lock_settings).pack(side="left")

        # -- Screenshot Protection (global, bukan per-vault - lihat catatan di kode) --
        box = ctk.CTkFrame(scroll, corner_radius=CARD_RADIUS)
        box.pack(fill="x", padx=25, pady=6)
        inner = ctk.CTkFrame(box, fg_color="transparent")
        inner.pack(fill="x", padx=15, pady=12)
        text_col = ctk.CTkFrame(inner, fg_color="transparent")
        text_col.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(text_col, text=self.tr("screenshot_protection_title"), font=AppFont(size=13, weight="bold"), anchor="w").pack(anchor="w")
        ctk.CTkLabel(
            text_col, text=self.tr("screenshot_protection_desc"),
            text_color="#888888", anchor="w", wraplength=440, justify="left",
        ).pack(anchor="w")
        self.screenshot_protection_switch_var = tk.BooleanVar(
            value=self.config_data.get("screenshot_protection_enabled", False)
        )
        ctk.CTkSwitch(
            inner, text="", variable=self.screenshot_protection_switch_var,
            command=self._toggle_screenshot_protection, width=40,
        ).pack(side="right")

        # -- Clipboard Protection (global, bukan per-vault) --
        box = ctk.CTkFrame(scroll, corner_radius=CARD_RADIUS)
        box.pack(fill="x", padx=25, pady=6)
        inner = ctk.CTkFrame(box, fg_color="transparent")
        inner.pack(fill="x", padx=15, pady=12)
        text_col = ctk.CTkFrame(inner, fg_color="transparent")
        text_col.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(text_col, text=self.tr("clipboard_protection_title"), font=AppFont(size=13, weight="bold"), anchor="w").pack(anchor="w")
        clear_seconds = self.config_data.get("clipboard_auto_clear_seconds", 30)
        ctk.CTkLabel(
            text_col, text=self.tr("clipboard_protection_desc").format(seconds=clear_seconds),
            text_color="#888888", anchor="w", wraplength=400, justify="left",
        ).pack(anchor="w")
        btn_col = ctk.CTkFrame(inner, fg_color="transparent")
        btn_col.pack(side="right")
        self.clipboard_protection_switch_var = tk.BooleanVar(
            value=self.config_data.get("clipboard_protection_enabled", True)
        )
        ctk.CTkSwitch(
            btn_col, text="", variable=self.clipboard_protection_switch_var,
            command=self._toggle_clipboard_protection, width=40,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btn_col, text=self.tr("btn_configure"), width=110, command=self.open_clipboard_protection_settings).pack(side="left")

        setting_row(
            self.tr("delete_vault_title"),
            self.tr("delete_vault_desc").format(name=av.get("name")),
            self.tr("btn_delete_vault"), self.delete_active_vault, danger=True,
        )

    # -- view: about ------------------------------------------------------
    def _build_about_view(self, parent):
        for w in parent.winfo_children():
            w.destroy()

        wrapper = ctk.CTkFrame(parent, fg_color="transparent")
        wrapper.pack(expand=True, fill="both")

        center = ctk.CTkFrame(wrapper, fg_color="transparent")
        center.place(relx=0.5, rely=0.42, anchor="center")

        ctk.CTkLabel(center, text="🗄", font=AppFont(size=56)).pack(pady=(0, 8))
        ctk.CTkLabel(center, text="Valcanum", font=AppFont(size=28, weight="bold")).pack()
        ctk.CTkLabel(center, text=self.tr("app_tagline"), text_color="#888888", font=AppFont(size=13)).pack(pady=(2, 4))

        version_badge = ctk.CTkFrame(center, fg_color=ACCENT_SOFT, corner_radius=999)
        version_badge.pack(pady=(4, 18))
        ctk.CTkLabel(
            version_badge, text="  " + self.tr("about_version").format(v=APP_VERSION) + "  ", text_color=ACCENT, font=AppFont(size=12, weight="bold"),
        ).pack(padx=2, pady=3)

        info_card = ctk.CTkFrame(center, corner_radius=CARD_RADIUS, width=420)
        info_card.pack(pady=(0, 16))
        info_inner = ctk.CTkFrame(info_card, fg_color="transparent")
        info_inner.pack(padx=24, pady=20)
        ctk.CTkLabel(
            info_inner,
            text=self.tr("about_desc"),
            justify="center", text_color="#888888",
        ).pack()

        sep = ctk.CTkFrame(center, height=1, fg_color=("gray80", "gray25"), width=380)
        sep.pack(pady=(0, 14))

        ctk.CTkLabel(
            center, text=self.tr("about_built"),
            text_color="#888888", font=AppFont(size=11),
        ).pack()
        ctk.CTkLabel(
            center, text=self.tr("about_formerly"),
            text_color="#888888", font=AppFont(size=11),
        ).pack(pady=(2, 0))

    # -- auto lock (berjalan per-vault, setiap vault punya policy sendiri) ----
    def _trigger_auto_lock_for_vault(self, vault: dict, reason: str):
        if not vault.get("auto_lock_enabled"):
            return
        triggers = vault.get("auto_lock_triggers", {})
        if not triggers.get(reason, False):
            return

        unlocked = [
            e for e in vault.get("folders", [])
            if not e.get("locked") and e["path"] not in self.paths_in_progress
        ]
        if not unlocked:
            return

        for entry in unlocked:
            try:
                if not entry.get("hidden"):
                    set_folder_hidden(entry["path"], True)
                    entry["hidden"] = True
                lock_folder_access(entry["path"])
                entry["locked"] = True
            except Exception:
                continue  # folder tertentu boleh gagal, lanjut ke folder lain

        reason_text = {
            "inactive": "tidak ada aktivitas", "lock": "komputer dikunci",
            "sleep": "komputer sleep", "logout": "user logout",
            "focus_loss": "aplikasi kehilangan fokus",
        }.get(reason, reason)
        log_event(self.config_data, f"Vault '{vault.get('name')}' otomatis dikunci (alasan: {reason_text})")
        if hasattr(self, "tree") and vault is self.get_active_vault():
            self.refresh_list()

    def _poll_idle(self):
        try:
            if IS_WINDOWS:
                locked_now = is_session_locked()
                lock_just_happened = locked_now and not self._last_lock_state
                self._last_lock_state = locked_now

                for vault in self.config_data.get("vaults", {}).values():
                    if not vault.get("auto_lock_enabled"):
                        continue
                    triggers = vault.get("auto_lock_triggers", {})

                    if triggers.get("inactive"):
                        threshold = vault.get("auto_lock_minutes", 5) * 60
                        if get_idle_seconds() >= threshold:
                            self._trigger_auto_lock_for_vault(vault, "inactive")

                    if triggers.get("lock") and lock_just_happened:
                        self._trigger_auto_lock_for_vault(vault, "lock")
        except Exception:
            pass
        self.after(5000, self._poll_idle)  # cek tiap 5 detik, ringan (panggilan API biasa)

    def _on_focus_out(self, event):
        if event.widget != self:
            return
        self.after(150, self._check_focus_lost)

    def _check_focus_lost(self):
        try:
            if self.focus_get() is None:  # None berarti fokus benar-benar keluar dari aplikasi
                for vault in self.config_data.get("vaults", {}).values():
                    self._trigger_auto_lock_for_vault(vault, "focus_loss")
        except Exception:
            pass

    def _update_auto_lock_desc(self):
        vault = self.get_active_vault()
        enabled = vault.get("auto_lock_enabled", False)
        minutes = vault.get("auto_lock_minutes", 5)
        triggers = vault.get("auto_lock_triggers", {})
        labels = {
            "inactive": self.tr("al_lbl_inactive"), "lock": self.tr("al_lbl_lock"), "sleep": self.tr("al_lbl_sleep"),
            "logout": self.tr("al_lbl_logout"), "focus_loss": self.tr("al_lbl_focus"),
        }
        active = [labels[k] for k in labels if triggers.get(k)]
        if enabled:
            text = self.tr("al_desc_on").format(
                minutes=minutes, triggers=', '.join(active) if active else self.tr("al_none_selected"),
            )
        else:
            text = self.tr("al_desc_off")
        self.auto_lock_desc_var.set(text)

    def _toggle_auto_lock(self):
        vault = self.get_active_vault()
        vault["auto_lock_enabled"] = self.auto_lock_switch_var.get()
        save_config(self.config_data)
        log_event(self.config_data, f"Auto Lock vault '{vault.get('name')}' {'diaktifkan' if vault['auto_lock_enabled'] else 'dinonaktifkan'}")
        self._update_auto_lock_desc()

    def open_auto_lock_settings(self):
        vault = self.get_active_vault()
        box = ctk.CTkToplevel(self)
        box.title(self.tr("al_dialog_title").format(name=vault.get('name')))
        W, H = 440, 460
        box.geometry(f"{W}x{H}")
        center_window(box, W, H)
        box.transient(self)
        box.grab_set()
        box.resizable(False, False)

        ctk.CTkLabel(
            box, text=self.tr("al_intro"),
            wraplength=400, justify="left",
        ).pack(padx=20, pady=(20, 10), anchor="w")

        minutes_frame = ctk.CTkFrame(box, fg_color="transparent")
        minutes_frame.pack(fill="x", padx=20, pady=(0, 10))
        ctk.CTkLabel(minutes_frame, text=self.tr("al_idle_label")).pack(side="left")
        minutes_entry = ctk.CTkEntry(minutes_frame, width=60)
        minutes_entry.insert(0, str(vault.get("auto_lock_minutes", 5)))
        minutes_entry.pack(side="left", padx=8)
        ctk.CTkLabel(minutes_frame, text=self.tr("al_minutes_unit")).pack(side="left")

        triggers = vault.get("auto_lock_triggers", {})
        trigger_vars = {}
        trigger_labels = [
            ("inactive", self.tr("al_trig_inactive")),
            ("lock", self.tr("al_trig_lock")),
            ("focus_loss", self.tr("al_trig_focus")),
        ]
        for key, label in trigger_labels:
            var = tk.BooleanVar(value=triggers.get(key, False))
            trigger_vars[key] = var
            ctk.CTkCheckBox(box, text=label, variable=var).pack(anchor="w", padx=20, pady=4)

        ctk.CTkLabel(
            box, text=self.tr("al_note"),
            text_color="#888888", wraplength=400, justify="left",
        ).pack(anchor="w", padx=20, pady=(10, 0))

        def save():
            try:
                minutes = int(minutes_entry.get())
                if minutes < 1:
                    raise ValueError
            except ValueError:
                messagebox.showerror(self.tr("msg_error"), self.tr("al_err_minutes"), parent=box)
                return
            vault["auto_lock_minutes"] = minutes
            updated_triggers = dict(vault.get("auto_lock_triggers", {}))
            updated_triggers.update({k: v.get() for k, v in trigger_vars.items()})
            vault["auto_lock_triggers"] = updated_triggers
            save_config(self.config_data)
            log_event(self.config_data, f"Pengaturan Auto Lock vault '{vault.get('name')}' diperbarui")
            self._update_auto_lock_desc()
            box.destroy()

        ctk.CTkButton(box, text=self.tr("btn_save"), command=save).pack(pady=15)

    # -- theme --------------------------------------------------------------
    def on_theme_change(self, value):
        ctk.set_appearance_mode(value)
        self.config_data["theme"] = value
        save_config(self.config_data)
        self.apply_treeview_style()

    def apply_treeview_style(self):
        mode = ctk.get_appearance_mode()  # "Light" atau "Dark"
        style = ttk.Style()
        style.theme_use("clam")
        if mode == "Dark":
            bg, fg, field_bg, sel = "#242424", "#e8e8e8", "#1e1e1e", ACCENT[1]
        else:
            bg, fg, field_bg, sel = "#f2f2f2", "#1a1a1a", "#ffffff", ACCENT[0]
        style.configure(
            "Treeview", background=field_bg, fieldbackground=field_bg, foreground=fg,
            rowheight=28, borderwidth=0, font=(FONT_FAMILY, 10),
        )
        style.configure("Treeview.Heading", background=bg, foreground=fg, borderwidth=0, font=(FONT_FAMILY, 10, "bold"))
        style.map("Treeview", background=[("selected", sel)], foreground=[("selected", "#ffffff")])

    # -- list -----------------------------------------------------------------
    def refresh_list(self):
        for row in self.tree.get_children():
            self.tree.delete(row)
        folders = self.get_active_vault().get("folders", [])
        valid_paths = {e["path"] for e in folders}
        self.checked_paths &= valid_paths  # buang path yang sudah tidak ada di daftar
        for entry in folders:
            hide_part, lock_part, enc_part = status_text(entry, self.tr)
            check_symbol = "☑" if entry["path"] in self.checked_paths else "☐"
            self.tree.insert(
                "", tk.END, iid=entry["path"],
                values=(check_symbol, entry["path"], hide_part, lock_part, enc_part),
            )

    def on_tree_click(self, event):
        region = self.tree.identify("region", event.x, event.y)
        if region != "cell":
            return
        col = self.tree.identify_column(event.x)
        row = self.tree.identify_row(event.y)
        if not row or col != "#1":
            return
        if row in self.checked_paths:
            self.checked_paths.discard(row)
        else:
            self.checked_paths.add(row)
        self.tree.set(row, "check", "☑" if row in self.checked_paths else "☐")

    def select_all(self):
        self.checked_paths = {e["path"] for e in self.get_active_vault().get("folders", [])}
        self.refresh_list()

    def deselect_all(self):
        self.checked_paths = set()
        self.refresh_list()

    def get_selected_entries(self):
        if not self.checked_paths:
            messagebox.showwarning(self.tr("msg_info"), self.tr("m_select_first"))
            return []
        folders = self.get_active_vault().get("folders", [])
        return [e for e in folders if e["path"] in self.checked_paths]

    def ask_master_password(self, title=None) -> bool:
        if title is None:
            title = self.tr("verify_default_title")
        vault = self.get_active_vault()

        if vault.get("windows_hello_enabled") and self.hello_available():
            if messagebox.askyesno(title, self.tr("hello_ask").format(name=vault.get('name'))):
                ok, detail = request_windows_hello_verification(
                    self.tr("hello_prompt").format(name=vault.get('name'))
                )
                if ok:
                    log_event(self.config_data, "Verifikasi berhasil menggunakan Windows Hello")
                    return True
                messagebox.showerror(self.tr("msg_failed"), self.tr("hello_failed").format(detail=detail))
                log_event(self.config_data, f"Percobaan verifikasi Windows Hello gagal: {detail}")
                return False

        if vault.get("security_key_credential") and HAS_FIDO2:
            if messagebox.askyesno(title, self.tr("sk_verify_ask").format(name=vault.get('name'))):
                ok, msg = self._run_fido2_operation(
                    self.tr("sk_verify_title"), self.tr("sk_touch"),
                    lambda: verify_security_key(vault["security_key_credential"]),
                )
                if ok:
                    log_event(self.config_data, "Verifikasi berhasil menggunakan Security Key")
                    return True
                messagebox.showerror(self.tr("msg_failed"), self.tr("sk_verify_failed").format(detail=msg))
                log_event(self.config_data, f"Percobaan verifikasi Security Key gagal: {msg}")
                return False

        prompt = self.tr("master_pw_prompt").format(name=vault.get('name'))
        if vault.get("pin_enabled"):
            prompt += self.tr("master_pw_or_pin")
        pw = self.ask_password_dialog(title, prompt, show_forgot_link=bool(vault.get("recovery_key_hash")))
        if pw is None:
            return False
        if verify_password(vault, pw):
            return True
        if vault.get("pin_enabled") and verify_pin(vault, pw):
            log_event(self.config_data, "Verifikasi berhasil menggunakan PIN")
            return True
        messagebox.showerror(self.tr("msg_error"), self.tr("wrong_pw_or_pin"))
        log_event(self.config_data, "Percobaan password/PIN salah")
        return False

    def show_result_summary(self, success, failed, verb_success, verb_failed):
        summary = self.tr("res_ok").format(n=len(success), verb=verb_success)
        if failed:
            detail = "\n".join(f"- {p}: {err}" for p, err in failed)
            summary += "\n\n" + self.tr("res_fail").format(n=len(failed), verb=verb_failed) + "\n" + detail
            messagebox.showwarning(self.tr("res_title_partial"), summary)
        else:
            messagebox.showinfo(self.tr("msg_success"), summary)

    # -- security key (FIDO2) helper: jalankan operasi blocking di background thread --
    def _run_fido2_operation(self, title, message, operation_fn):
        """Jalankan operasi FIDO2 (register/verify) - keduanya BLOCKING
        menunggu sentuhan fisik - di background thread dengan dialog
        progress, supaya UI tidak freeze. operation_fn: callable() -> (bool, str)."""
        result_holder = {}
        box = ctk.CTkToplevel(self)
        box.title(title)
        W, H = 380, 160
        box.geometry(f"{W}x{H}")
        center_window(box, W, H)
        box.transient(self)
        box.grab_set()
        box.protocol("WM_DELETE_WINDOW", lambda: None)
        self.protect_window(box)

        ctk.CTkLabel(box, text=message, wraplength=340, justify="left").pack(padx=20, pady=(20, 10))
        bar = ctk.CTkProgressBar(box, mode="indeterminate")
        bar.pack(fill="x", padx=20, pady=10)
        bar.start()

        result_queue = queue.Queue()

        def worker():
            try:
                ok, msg = operation_fn()
            except Exception as e:
                ok, msg = False, f"Error tak terduga: {e}"
            result_queue.put((ok, msg))

        threading.Thread(target=worker, daemon=True).start()

        def poll():
            try:
                ok, msg = result_queue.get_nowait()
                bar.stop()
                box.destroy()
                result_holder["ok"] = ok
                result_holder["msg"] = msg
                return
            except queue.Empty:
                pass
            box.after(100, poll)

        box.after(100, poll)
        box.wait_window()
        return result_holder.get("ok", False), result_holder.get("msg", self.tr("fb_no_response"))

    def run_bulk_action(self, entries, worker, title, verb_success, verb_failed, on_complete=None):
        """Jalankan `worker(entry)` untuk setiap entry di background thread
        sambil menampilkan progress bar, supaya UI tidak macet saat memproses
        folder besar (icacls/atribut pada folder besar bisa memakan waktu).

        CATATAN PENTING: method ini ASYNCHRONOUS - kembali (return) seketika
        setelah menjadwalkan background thread, BUKAN menunggu sampai proses
        selesai. Kalau ada yang perlu dijalankan setelah proses BENAR-BENAR
        tuntas (mis. refresh tampilan halaman lain yang menampilkan status
        hasil aksi ini), pakai parameter on_complete - JANGAN taruh kode
        setelah pemanggilan run_bulk_action() dengan asumsi itu jalan
        belakangan, karena akan jalan duluan sebelum prosesnya selesai.

        Selama proses berjalan, folder yang diproses ditandai di
        self.paths_in_progress supaya Auto Lock (yang jalan di timer latar
        belakang, tetap aktif meski ada dialog modal) tidak ikut mengunci
        folder yang sedang diproses - itu race condition yang pernah
        menyebabkan sebagian file gagal terenkripsi di tengah proses."""
        in_progress_paths = {e["path"] for e in entries}
        self.paths_in_progress |= in_progress_paths

        progress = ctk.CTkToplevel(self)
        progress.title(title)
        W, H = 440, 150
        progress.geometry(f"{W}x{H}")
        center_window(progress, W, H)
        progress.transient(self)
        progress.grab_set()
        progress.protocol("WM_DELETE_WINDOW", lambda: None)  # cegah ditutup paksa saat proses

        status_var = tk.StringVar(value=self.tr("prog_status0").format(n=len(entries)))
        ctk.CTkLabel(progress, textvariable=status_var, wraplength=400, justify="left").pack(pady=(20, 10), padx=20)
        bar = ctk.CTkProgressBar(progress, mode="indeterminate")
        bar.pack(fill="x", padx=20, pady=5)
        bar.start()
        ctk.CTkLabel(
            progress, text=self.tr("prog_wait"),
            text_color="#888888",
        ).pack(pady=(5, 0))

        result_queue = queue.Queue()

        def worker_thread():
            success, failed = [], []
            for i, entry in enumerate(entries, 1):
                result_queue.put(("progress", i, entry["path"]))
                try:
                    worker(entry)
                    success.append(entry["path"])
                except Exception as e:
                    failed.append((entry["path"], str(e)))
            result_queue.put(("done", success, failed))

        threading.Thread(target=worker_thread, daemon=True).start()

        def poll():
            try:
                while True:
                    item = result_queue.get_nowait()
                    if item[0] == "progress":
                        _, i, path = item
                        status_var.set(self.tr("prog_status").format(i=i, n=len(entries), path=path))
                    elif item[0] == "done":
                        _, success, failed = item
                        bar.stop()
                        progress.grab_release()
                        progress.destroy()
                        self.paths_in_progress -= in_progress_paths
                        save_config(self.config_data)
                        self.refresh_list()
                        self.show_result_summary(success, failed, verb_success, verb_failed)
                        if on_complete:
                            on_complete()
                        return
            except queue.Empty:
                pass
            progress.after(100, poll)

        progress.after(100, poll)

    # -- tambah folder (satu per satu, default) --------------------------------
    def find_folder_in_other_vaults(self, path: str):
        """Cek apakah `path` sudah terdaftar di vault MANA PUN (termasuk vault
        aktif). Mengembalikan nama vault yang memilikinya, atau None kalau
        belum terdaftar di mana pun. Perlu dicegah lintas-vault karena
        kunci/sembunyikan bekerja di level folder fisik - kalau folder yang
        sama ada di 2 vault, membuka salah satu otomatis membuka yang lain."""
        for vault in self.config_data.get("vaults", {}).values():
            if any(e["path"] == path for e in vault.get("folders", [])):
                return vault.get("name")
        return None

    def _warn_duplicate_folders(self):
        """Deteksi folder yang sudah kadung terdaftar di lebih dari satu
        vault (dari sebelum validasi ini ada) dan beri tahu pengguna.
        Vault decoy sengaja DILEWATI dari pengecekan ini - kalau ikut
        dicek, nama vault decoy bisa bocor lewat dialog peringatan ini
        dan merusak tujuan kerahasiaannya."""
        seen = {}
        for vault in self.config_data.get("vaults", {}).values():
            if vault.get("is_decoy"):
                continue
            for entry in vault.get("folders", []):
                seen.setdefault(entry["path"], []).append(vault.get("name"))
        duplicates = {path: names for path, names in seen.items() if len(names) > 1}
        if not duplicates:
            return
        lines = [self.tr("dup_line").format(path=path, vaults=', '.join(names)) for path, names in duplicates.items()]
        messagebox.showwarning(
            self.tr("dup_title"),
            self.tr("dup_body") + "\n".join(lines) + self.tr("dup_suggest"),
        )
        log_event(self.config_data, f"Ditemukan {len(duplicates)} folder terdaftar di lebih dari satu vault")

    def open_add_dialog(self):
        folder = filedialog.askdirectory(title=self.tr("add_dialog_title"))
        if not folder:
            return
        folder = os.path.normpath(folder)

        owner_vault_name = self.find_folder_in_other_vaults(folder)
        if owner_vault_name:
            active_name = self.get_active_vault().get("name")
            if owner_vault_name == active_name:
                messagebox.showwarning(self.tr("msg_info"), self.tr("m_dup_same"))
            else:
                messagebox.showwarning(
                    self.tr("msg_info"), self.tr("m_dup_other").format(name=owner_vault_name),
                )
            return

        vault = self.get_active_vault()
        vault.setdefault("folders", []).append({"path": folder, "hidden": False, "locked": False, "encrypted": False})
        save_config(self.config_data)
        self.refresh_list()

    # -- aksi: sembunyikan / tampilkan (tanpa password) -----------------------
    def action_hide(self, hide: bool):
        entries = self.get_selected_entries()
        if not entries:
            return
        entries = [e for e in entries if e.get("hidden", False) != hide]
        if not entries:
            messagebox.showinfo(self.tr("msg_info"), self.tr("m_same_visibility"))
            return

        def worker(entry):
            set_folder_hidden(entry["path"], hide)
            entry["hidden"] = hide
            log_event(self.config_data, f"Folder {'disembunyikan' if hide else 'ditampilkan'}: {entry['path']}")

        title = self.tr("prog_hiding") if hide else self.tr("prog_showing")
        self.run_bulk_action(entries, worker, title, self.tr("v_ok_status"), self.tr("v_fail_changed"))

    # -- aksi: kunci / buka kunci (butuh password) -----------------------------
    def action_lock(self, lock: bool):
        entries = self.get_selected_entries()
        if not entries:
            return
        entries = [e for e in entries if e.get("locked", False) != lock]
        if not entries:
            messagebox.showinfo(self.tr("msg_info"), self.tr("m_same_lock"))
            return
        title = self.tr("pwt_lock") if lock else self.tr("pwt_unlock")
        if not self.ask_master_password(title):
            return

        def worker(entry):
            if lock:
                lock_folder_access(entry["path"])
            else:
                unlock_folder_access(entry["path"])
            entry["locked"] = lock
            log_event(self.config_data, f"Folder {'dikunci' if lock else 'dibuka kuncinya'}: {entry['path']}")

        progress_title = self.tr("prog_locking") if lock else self.tr("prog_unlocking")
        self.run_bulk_action(entries, worker, progress_title, self.tr("v_ok_lockstatus"), self.tr("v_fail_changed"))

    # -- aksi gabungan ---------------------------------------------------------
    def action_lock_and_hide(self):
        entries = self.get_selected_entries()
        if not entries:
            return
        if not self.ask_master_password(self.tr("pwt_lockhide")):
            return

        def worker(entry):
            # PENTING: sembunyikan dulu, baru kunci - bukan sebaliknya.
            # Izin "Modify" yang dipakai untuk mengunci turut memblokir hak
            # mengubah atribut folder (Write Attributes), jadi kalau folder
            # sudah dikunci lebih dulu, langkah menyembunyikan akan gagal
            # Access Denied.
            if not entry.get("hidden"):
                set_folder_hidden(entry["path"], True)
                entry["hidden"] = True
            if not entry.get("locked"):
                lock_folder_access(entry["path"])
                entry["locked"] = True
            log_event(self.config_data, f"Folder dikunci & disembunyikan: {entry['path']}")

        self.run_bulk_action(
            entries, worker, self.tr("prog_lockhide"),
            self.tr("v_ok_lockhide"), self.tr("v_fail_processed"),
        )

    def action_unlock_and_unhide(self):
        entries = self.get_selected_entries()
        if not entries:
            return
        if not self.ask_master_password(self.tr("pwt_unlockshow")):
            return

        def worker(entry):
            # Urutan sebaliknya: buka kunci dulu (mengembalikan hak Write
            # Attributes), baru tampilkan kembali.
            if entry.get("locked"):
                unlock_folder_access(entry["path"])
                entry["locked"] = False
            if entry.get("hidden"):
                set_folder_hidden(entry["path"], False)
                entry["hidden"] = False
            log_event(self.config_data, f"Folder dibuka kunci & ditampilkan: {entry['path']}")

        self.run_bulk_action(
            entries, worker, self.tr("prog_unlockshow"),
            self.tr("v_ok_unlockshow"), self.tr("v_fail_opened"),
        )

    # -- hapus dari daftar ------------------------------------------------------
    def remove_selected(self):
        entries = self.get_selected_entries()
        if not entries:
            return
        blocked = [e["path"] for e in entries if e.get("hidden") or e.get("locked") or e.get("encrypted")]
        if blocked:
            messagebox.showwarning(
                self.tr("msg_info"), self.tr("m_remove_blocked") + "\n".join(blocked),
            )
            return
        if not messagebox.askyesno(self.tr("msg_confirm"), self.tr("m_remove_confirm")):
            return
        remove_paths = {e["path"] for e in entries}
        vault = self.get_active_vault()
        vault["folders"] = [e for e in vault["folders"] if e["path"] not in remove_paths]
        save_config(self.config_data)
        self.refresh_list()

    # -- dashboard security status ----------------------------------------
    def _build_dashboard_view(self, parent):
        for w in parent.winfo_children():
            w.destroy()

        av = self.get_active_vault()
        folders = av.get("folders", [])
        total = len(folders)
        locked_count = sum(1 for f in folders if f.get("locked"))
        hidden_count = sum(1 for f in folders if f.get("hidden"))

        pw_strength = av.get("password_strength", "Tidak diketahui")
        pw_color = {"Kuat": "green", "Sedang": "yellow"}.get(pw_strength, "red")

        score = 0
        score += {"Kuat": 2, "Sedang": 1}.get(pw_strength, 0)
        if total > 0 and locked_count == total:
            score += 2
        elif locked_count > 0:
            score += 1
        encrypted_count_for_score = sum(1 for f in folders if f.get("encrypted"))
        if encrypted_count_for_score > 0:
            score += 1
        if score >= 5:
            vault_label, vault_color = self.tr("dash_str_strong"), "green"
        elif score >= 2:
            vault_label, vault_color = self.tr("dash_str_medium"), "yellow"
        else:
            vault_label, vault_color = self.tr("dash_str_weak"), "red"

        def status_row(box, label, value, color, note=None):
            row = ctk.CTkFrame(box, fg_color="transparent")
            row.pack(fill="x", pady=5)
            ctk.CTkLabel(row, text=label, anchor="w", width=190, font=AppFont(size=13)).pack(side="left")
            badge_colors = BADGE_COLORS[color]
            badge = ctk.CTkFrame(row, fg_color=badge_colors["bg"], corner_radius=999)
            badge.pack(side="left")
            ctk.CTkLabel(
                badge, text=f"  {value}  ", text_color=badge_colors["fg"],
                font=AppFont(size=12, weight="bold"),
            ).pack(padx=2, pady=3)
            if note:
                ctk.CTkLabel(box, text=note, text_color="#888888", wraplength=520, justify="left").pack(anchor="w", padx=(0, 0), pady=(2, 6))

        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.pack(fill="x", padx=28, pady=(24, 4))
        title_row = ctk.CTkFrame(header, fg_color="transparent")
        title_row.pack(fill="x")
        ctk.CTkLabel(title_row, text="📊", font=AppFont(size=20)).pack(side="left", padx=(0, 8))
        ctk.CTkLabel(title_row, text=self.tr("dashboard_title"), font=AppFont(size=20, weight="bold")).pack(side="left")
        ctk.CTkButton(
            title_row, text=self.tr("btn_refresh"), width=100, corner_radius=8,
            command=lambda: self._build_dashboard_view(parent),
        ).pack(side="right")
        ctk.CTkLabel(header, text=av.get("name"), text_color="#888888", font=AppFont(size=13)).pack(anchor="w", pady=(2, 0))

        status_box = ctk.CTkFrame(parent, corner_radius=CARD_RADIUS)
        status_box.pack(fill="x", padx=28, pady=(14, 16))
        inner = ctk.CTkFrame(status_box, fg_color="transparent")
        inner.pack(fill="x", padx=18, pady=18)

        status_row(inner, "Vault Security", vault_label, vault_color)
        encrypted_count = sum(1 for f in folders if f.get("encrypted"))
        if encrypted_count > 0:
            status_row(
                inner, "Encryption", self.tr("dash_enc_active").format(n=encrypted_count, total=total), "green",
            )
        else:
            status_row(
                inner, "Encryption", self.tr("dash_enc_none"), "red",
                note=self.tr("dash_enc_note"),
            )
        status_row(
            inner, "Password",
            self.tr({"Kuat": "dash_str_strong", "Sedang": "dash_str_medium", "Lemah": "dash_str_weak"}.get(pw_strength, "dash_str_unknown")),
            pw_color,
        )
        auto_lock_on = av.get("auto_lock_enabled", False)
        auto_lock_minutes = av.get("auto_lock_minutes", 5)
        status_row(
            inner, "Auto Lock",
            self.tr("dash_al_minutes").format(minutes=auto_lock_minutes) if auto_lock_on else self.tr("dash_off"),
            "green" if auto_lock_on else "red",
        )
        clipboard_on = self.config_data.get("clipboard_protection_enabled", True)
        status_row(
            inner, "Clipboard Protection",
            self.tr("dash_on") if clipboard_on else self.tr("dash_off"),
            "green" if clipboard_on else "red",
        )

        folder_header = ctk.CTkFrame(parent, fg_color="transparent")
        folder_header.pack(fill="x", padx=28)
        ctk.CTkLabel(folder_header, text=self.tr("dashboard_folder_section"), font=AppFont(size=15, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(
            folder_header,
            text=self.tr("dashboard_folder_summary").format(locked=locked_count, total=total, hidden=hidden_count),
            text_color="#888888",
        ).pack(anchor="w", pady=(0, 8))

        list_box = ctk.CTkScrollableFrame(parent, corner_radius=CARD_RADIUS)
        list_box.pack(fill="both", expand=True, padx=28, pady=(0, 24))

        if not folders:
            ctk.CTkLabel(list_box, text=self.tr("dashboard_no_folders"), text_color="#888888").pack(anchor="w", pady=10, padx=6)
        else:
            for entry in folders:
                row = ctk.CTkFrame(list_box, fg_color="transparent")
                row.pack(fill="x", pady=3, padx=4)
                name = os.path.basename(entry["path"].rstrip("\\/")) or entry["path"]
                icon = "🔒" if entry.get("locked") else "🔓"
                ctk.CTkLabel(row, text=name, anchor="w", width=280).pack(side="left")
                ctk.CTkLabel(row, text=icon, anchor="e").pack(side="left")

    # -- security activity log -------------------------------------------
    def _build_activity_view(self, parent):
        ctk.CTkLabel(
            parent, text=self.tr("activity_title"), font=AppFont(size=20, weight="bold"),
        ).pack(anchor="w", padx=28, pady=(24, 5))
        ctk.CTkLabel(
            parent,
            text=self.tr("activity_desc"),
            justify="left", text_color="#888888",
        ).pack(anchor="w", padx=28, pady=(0, 12))

        tree_card = ctk.CTkFrame(parent, corner_radius=CARD_RADIUS)
        tree_card.pack(fill="both", expand=True, padx=28, pady=(0, 6))
        columns = ("time", "event")
        self.activity_tree = ttk.Treeview(tree_card, columns=columns, show="headings", height=16)
        self.activity_tree.heading("time", text=self.tr("activity_col_time"))
        self.activity_tree.heading("event", text=self.tr("activity_col_event"))
        self.activity_tree.column("time", width=160)
        self.activity_tree.column("event", width=500)
        self.activity_tree.pack(fill="both", expand=True, padx=12, pady=12)

        def clear_log():
            if not messagebox.askyesno(self.tr("btn_ok"), self.tr("activity_clear_confirm")):
                return
            self.config_data["activity_log"] = []
            save_config(self.config_data)
            self.refresh_activity_log()

        btn_row = ctk.CTkFrame(parent, fg_color="transparent")
        btn_row.pack(fill="x", padx=28, pady=(0, 20))
        ctk.CTkButton(btn_row, text=self.tr("btn_refresh"), width=100, corner_radius=8, command=self.refresh_activity_log).pack(side="right")
        ctk.CTkButton(
            btn_row, text=self.tr("btn_clear_log"), width=130, corner_radius=8, fg_color="gray40", hover_color="gray30", command=clear_log,
        ).pack(side="right", padx=8)

    def refresh_activity_log(self):
        for row in self.activity_tree.get_children():
            self.activity_tree.delete(row)
        entries = list(reversed(self.config_data.get("activity_log", [])))
        for entry in entries:
            self.activity_tree.insert("", tk.END, values=(entry["time"], entry["event"]))

    # -- riwayat akses folder -------------------------------------------
    def show_access_history(self):
        dialog = ctk.CTkToplevel(self)
        dialog.title(self.tr("ah_title"))
        W, H = 820, 560
        dialog.geometry(f"{W}x{H}")
        center_window(dialog, W, H)
        dialog.transient(self)
        self.protect_window(dialog)

        tabs = ctk.CTkTabview(dialog, width=W - 30, height=H - 30)
        tabs.pack(fill="both", expand=True, padx=10, pady=10)
        tab_light = tabs.add(self.tr("ah_tab_light"))
        tab_full = tabs.add(self.tr("ah_tab_full"))

        self._build_light_history_tab(tab_light)
        self._build_full_history_tab(tab_full)

    def _build_light_history_tab(self, tab):
        ctk.CTkLabel(
            tab, text=self.tr("ah_light_desc"), justify="left",
        ).pack(anchor="w", padx=10, pady=(10, 5))

        columns = ("time", "name", "path", "type", "source")
        tree = ttk.Treeview(tab, columns=columns, show="headings", height=13)
        tree.heading("time", text=self.tr("activity_col_time"))
        tree.heading("name", text=self.tr("ah_col_name"))
        tree.heading("path", text=self.tr("ah_col_path"))
        tree.heading("type", text=self.tr("ah_col_type"))
        tree.heading("source", text=self.tr("ah_col_source"))
        tree.column("time", width=130)
        tree.column("name", width=140)
        tree.column("path", width=250)
        tree.column("type", width=60, anchor="center")
        tree.column("source", width=140)
        tree.pack(fill="both", expand=True, padx=10)

        status_var = tk.StringVar(value="")
        ctk.CTkLabel(tab, textvariable=status_var, text_color="#888888").pack(anchor="w", padx=10, pady=(6, 0))

        def refresh():
            for row in tree.get_children():
                tree.delete(row)
            if not IS_WINDOWS:
                status_var.set(self.tr("ah_win_only"))
                return
            if not HAS_WIN32COM:
                status_var.set(self.tr("ah_no_pywin32"))
            else:
                status_var.set("")
            items = get_folder_access_history()
            for item in items:
                waktu = item["time"].strftime("%Y-%m-%d %H:%M:%S") if item["time"] else "-"
                tipe = "Folder" if item["is_folder"] else "File"
                tree.insert("", tk.END, values=(waktu, item["name"], item["path"], tipe, item["source"]))
            if not items:
                status_var.set((status_var.get() + self.tr("ah_none_found")).strip())

        ctk.CTkButton(tab, text=self.tr("btn_refresh"), command=refresh).pack(anchor="e", padx=10, pady=10)
        refresh()

    def _build_full_history_tab(self, tab):
        admin_ok = is_admin()
        warn_text = self.tr("ah_full_warn")
        if not admin_ok:
            warn_text += self.tr("ah_not_admin")

        ctk.CTkLabel(tab, text=warn_text, justify="left", text_color=("#8a5b00" if admin_ok else "#c0392b")).pack(
            anchor="w", padx=10, pady=(10, 5)
        )

        control_row = ctk.CTkFrame(tab, fg_color="transparent")
        control_row.pack(fill="x", padx=10, pady=(0, 5))

        def on_enable():
            entries = self.get_selected_entries()
            if not entries:
                return
            if not admin_ok:
                messagebox.showerror(self.tr("ah_need_admin_title"), self.tr("ah_need_admin"))
                return
            try:
                enable_object_access_audit_policy()
            except Exception as e:
                messagebox.showerror(self.tr("msg_failed"), self.tr("ah_policy_fail").format(err=e))
                return
            success, failed = [], []
            for entry in entries:
                try:
                    set_folder_audit(entry["path"], True)
                    success.append(entry["path"])
                except Exception as e:
                    failed.append((entry["path"], str(e)))
            self.show_result_summary(success, failed, self.tr("ah_v_ok_on"), self.tr("ah_v_fail_on"))

        def on_disable():
            entries = self.get_selected_entries()
            if not entries:
                return
            if not admin_ok:
                messagebox.showerror(self.tr("ah_need_admin_title"), self.tr("ah_need_admin"))
                return
            success, failed = [], []
            for entry in entries:
                try:
                    set_folder_audit(entry["path"], False)
                    success.append(entry["path"])
                except Exception as e:
                    failed.append((entry["path"], str(e)))
            self.show_result_summary(success, failed, self.tr("ah_v_ok_off"), self.tr("ah_v_fail_off"))

        ctk.CTkButton(control_row, text=self.tr("btn_audit_on"), width=260, command=on_enable).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            control_row, text=self.tr("btn_audit_off"), width=260,
            fg_color="gray40", hover_color="gray30", command=on_disable,
        ).pack(side="left")

        columns = ("time", "user", "path", "access", "process", "result")
        tree = ttk.Treeview(tab, columns=columns, show="headings", height=11)
        headings = {
            "time": self.tr("activity_col_time"), "user": self.tr("ah_col_user"), "path": self.tr("ah_col_pathfile"),
            "access": self.tr("ah_col_access"), "process": self.tr("ah_col_process"), "result": self.tr("ah_col_result"),
        }
        widths = {"time": 130, "user": 100, "path": 240, "access": 140, "process": 130, "result": 70}
        for col in columns:
            tree.heading(col, text=headings[col])
            tree.column(col, width=widths[col], anchor="center" if col in ("result",) else "w")
        tree.pack(fill="both", expand=True, padx=10, pady=(8, 0))

        status_var = tk.StringVar(value=self.tr("ah_status_initial"))
        ctk.CTkLabel(tab, textvariable=status_var, text_color="#888888", wraplength=760, justify="left").pack(anchor="w", padx=10, pady=(6, 0))

        def refresh_log():
            for row in tree.get_children():
                tree.delete(row)
            if not admin_ok:
                status_var.set(self.tr("ah_status_need_admin"))
                return
            try:
                events = get_audit_events()
            except Exception as e:
                status_var.set(self.tr("ah_status_read_fail").format(err=e))
                return
            audited_paths = [e["path"] for e in self.get_active_vault().get("folders", [])]
            shown = 0
            for ev in events:
                obj_name = ev.get("ObjectName", "")
                if audited_paths and not any(obj_name.lower().startswith(p.lower()) for p in audited_paths):
                    continue
                waktu = ev.get("time", "-")
                user = ev.get("SubjectUserName", "-")
                access = ev.get("AccessList", "-").strip().replace("\r\n", " ").replace("\t", " ")
                process = ev.get("ProcessName", "-")
                tree.insert("", tk.END, values=(waktu, user, obj_name, access, process, "Event"))
                shown += 1
            status_var.set(self.tr("ah_status_shown").format(n=shown))

        ctk.CTkButton(tab, text=self.tr("btn_refresh_audit"), command=refresh_log).pack(anchor="e", padx=10, pady=10)

    # -- ganti password -----------------------------------------------------
    def change_password(self):
        if not self.ask_master_password(self.tr("cp_old_title")):
            return
        pw = self.ask_password_dialog(
            self.tr("cp_new_title"), self.tr("cp_new_prompt"), confirm=True
        )
        if pw is None:
            return
        set_master_password(self.get_active_vault(), pw)
        save_config(self.config_data)
        log_event(self.config_data, "Password master diganti")
        messagebox.showinfo(self.tr("msg_success"), self.tr("cp_done"))

    # -- atur PIN -----------------------------------------------------------
    def open_pin_settings(self):
        if not self.ask_master_password(self.tr("pin_verify_title")):
            return
        vault = self.get_active_vault()

        box = ctk.CTkToplevel(self)
        box.title(self.tr("pin_dialog_title").format(name=vault.get('name')))
        W, H = 400, 300
        box.geometry(f"{W}x{H}")
        center_window(box, W, H)
        box.transient(self)
        box.grab_set()
        box.resizable(False, False)

        status = self.tr("pin_status_active") if vault.get("pin_enabled") else self.tr("pin_status_inactive")
        ctk.CTkLabel(box, text=self.tr("pin_status").format(status=status), font=AppFont(weight="bold")).pack(padx=20, pady=(20, 10))
        ctk.CTkLabel(
            box, text=self.tr("pin_dialog_desc"),
            wraplength=360, justify="left", text_color="#888888",
        ).pack(padx=20, pady=(0, 10))

        entry1 = ctk.CTkEntry(box, show="*", width=300, placeholder_text=self.tr("pin_placeholder_new"))
        entry1.pack(padx=20, pady=4)
        entry2 = ctk.CTkEntry(box, show="*", width=300, placeholder_text=self.tr("pin_placeholder_repeat"))
        entry2.pack(padx=20, pady=4)

        error_var = tk.StringVar(value="")
        ctk.CTkLabel(box, textvariable=error_var, text_color="#e05555", wraplength=360).pack(pady=(6, 0))

        def save_pin():
            pin1 = entry1.get().strip()
            pin2 = entry2.get().strip()
            if not pin1.isdigit() or not (4 <= len(pin1) <= 8):
                error_var.set(self.tr("pin_err_format"))
                return
            if pin1 != pin2:
                error_var.set(self.tr("pin_err_mismatch"))
                return
            set_pin(vault, pin1)
            save_config(self.config_data)
            log_event(self.config_data, f"PIN vault '{vault.get('name')}' diaktifkan/diperbarui")
            messagebox.showinfo(self.tr("msg_success"), self.tr("pin_saved"), parent=box)
            box.destroy()

        def remove_pin():
            if not vault.get("pin_enabled"):
                messagebox.showinfo(self.tr("msg_info"), self.tr("pin_not_active"), parent=box)
                return
            if not messagebox.askyesno(self.tr("msg_confirm"), self.tr("pin_disable_confirm"), parent=box):
                return
            disable_pin(vault)
            save_config(self.config_data)
            log_event(self.config_data, f"PIN vault '{vault.get('name')}' dinonaktifkan")
            messagebox.showinfo(self.tr("msg_success"), self.tr("pin_disabled"), parent=box)
            box.destroy()

        btn_frame = ctk.CTkFrame(box, fg_color="transparent")
        btn_frame.pack(pady=15)
        ctk.CTkButton(btn_frame, text=self.tr("btn_save_pin"), width=110, command=save_pin).pack(side="left", padx=5)
        ctk.CTkButton(
            btn_frame, text=self.tr("btn_disable_pin"), width=130, fg_color="gray40", hover_color="gray30", command=remove_pin,
        ).pack(side="left", padx=5)

    # -- recovery key ---------------------------------------------------------
    def open_generate_recovery_key(self):
        vault = self.get_active_vault()
        if vault.get("recovery_key_hash"):
            if not self.ask_master_password(self.tr("rk_regen_verify").format(name=vault.get('name'))):
                return
            if not messagebox.askyesno(self.tr("msg_confirm"), self.tr("rk_regen_confirm")):
                return

        new_key = generate_recovery_key()
        set_recovery_key(vault, new_key)
        save_config(self.config_data)
        log_event(self.config_data, f"Recovery key vault '{vault.get('name')}' dibuat/diperbarui")
        self.show_recovery_key_dialog(new_key, vault.get("name"))

    def show_recovery_key_dialog(self, key: str, vault_name: str):
        box = ctk.CTkToplevel(self)
        box.title(self.tr("rk_dialog_title"))
        W, H = 460, 400
        box.geometry(f"{W}x{H}")
        center_window(box, W, H)
        box.transient(self)
        box.grab_set()
        box.resizable(False, False)
        box.protocol("WM_DELETE_WINDOW", lambda: None)  # cegah ditutup tanpa konfirmasi "sudah simpan"
        self.protect_window(box)

        ctk.CTkLabel(
            box, text=self.tr("rk_heading").format(name=vault_name),
            font=AppFont(size=15, weight="bold"),
        ).pack(padx=20, pady=(20, 5))
        ctk.CTkLabel(
            box, text=self.tr("rk_save_warning"),
            text_color="#c0392b", wraplength=400, justify="left",
        ).pack(padx=20, pady=(0, 10))

        key_box = ctk.CTkEntry(box, width=400, justify="center", font=AppFont(size=15, weight="bold"))
        key_box.insert(0, key)
        key_box.configure(state="readonly")
        key_box.pack(padx=20, pady=5)

        ctk.CTkLabel(
            box, text=self.tr("rk_scope_warning"),
            text_color="#888888", wraplength=400, justify="left",
        ).pack(padx=20, pady=(10, 15))

        def copy_key():
            self.copy_sensitive_to_clipboard(key)
            if self.config_data.get("clipboard_protection_enabled", True):
                seconds = self.config_data.get("clipboard_auto_clear_seconds", 30)
                messagebox.showinfo(
                    self.tr("rk_copied_title"), self.tr("rk_copied").format(seconds=seconds), parent=box,
                )

        def send_email():
            subject = self.tr("rk_email_subject").format(name=vault_name)
            body = self.tr("rk_email_body").format(name=vault_name, key=key)
            open_email_draft(subject, body)

        btn_row = ctk.CTkFrame(box, fg_color="transparent")
        btn_row.pack(pady=5)
        ctk.CTkButton(btn_row, text=self.tr("btn_copy"), width=110, command=copy_key).pack(side="left", padx=5)
        ctk.CTkButton(btn_row, text=self.tr("btn_send_email"), width=130, command=send_email).pack(side="left", padx=5)

        ctk.CTkButton(
            box, text=self.tr("btn_saved_it"), width=200, fg_color="#2f6e3f", hover_color="#255a33",
            command=box.destroy,
        ).pack(pady=15)

    def open_recovery_flow(self):
        vault = self.get_active_vault()
        if not vault.get("recovery_key_hash"):
            messagebox.showinfo(self.tr("msg_info"), self.tr("rk_flow_none").format(name=vault.get('name')))
            return

        key = self.ask_password_dialog(
            self.tr("rk_flow_title"),
            self.tr("rk_flow_prompt").format(name=vault.get('name')),
        )
        if key is None:
            return
        if not verify_recovery_key(vault, key):
            messagebox.showerror(self.tr("msg_error"), self.tr("rk_flow_wrong"))
            log_event(self.config_data, "Percobaan recovery key salah")
            return

        messagebox.showwarning(self.tr("rk_flow_ok_title"), self.tr("rk_flow_ok"))
        new_pw = self.ask_password_dialog(
            self.tr("rk_flow_newpw_title"), self.tr("rk_flow_newpw_prompt"), confirm=True
        )
        if new_pw is None:
            return
        set_master_password(vault, new_pw)
        save_config(self.config_data)
        log_event(self.config_data, f"Password vault '{vault.get('name')}' direset lewat recovery key")
        messagebox.showinfo(self.tr("msg_success"), self.tr("rk_flow_done"))

    # -- decoy vault ------------------------------------------------------
    def open_setup_decoy_vault(self):
        vault = self.get_active_vault()
        if not self.ask_master_password(self.tr("verify_vault_title").format(name=vault.get('name'))):
            return
        if not messagebox.askyesno(self.tr("decoy_setup_title"), self.tr("decoy_setup_confirm")):
            return

        decoy_pw = self.ask_password_dialog(
            self.tr("decoy_pw_title"),
            self.tr("decoy_pw_prompt").format(name=vault.get('name')),
            confirm=True,
        )
        if decoy_pw is None:
            return
        if verify_password(vault, decoy_pw):
            messagebox.showerror(self.tr("msg_error"), self.tr("decoy_err_same"))
            return

        decoy_id = secrets.token_hex(4)
        decoy_vault = new_vault_dict(f"{vault.get('name')} (decoy)")
        decoy_vault["is_decoy"] = True
        set_master_password(decoy_vault, decoy_pw)
        self.config_data["vaults"][decoy_id] = decoy_vault
        vault["decoy_vault_id"] = decoy_id
        save_config(self.config_data)
        log_event(self.config_data, "Decoy Vault diaktifkan untuk salah satu vault")
        messagebox.showinfo(self.tr("msg_success"), self.tr("decoy_created"))
        self._build_settings_view_refresh()

    def open_manage_decoy_vault(self):
        vault = self.get_active_vault()
        decoy_id = vault.get("decoy_vault_id")
        if not decoy_id or decoy_id not in self.config_data["vaults"]:
            messagebox.showinfo(self.tr("msg_info"), self.tr("decoy_none"))
            return
        if not self.ask_master_password(self.tr("verify_vault_title").format(name=vault.get('name'))):
            return
        decoy_vault = self.config_data["vaults"][decoy_id]

        box = ctk.CTkToplevel(self)
        box.title(self.tr("decoy_manage_title"))
        W, H = 420, 260
        box.geometry(f"{W}x{H}")
        center_window(box, W, H)
        box.transient(self)
        box.grab_set()
        box.resizable(False, False)
        self.protect_window(box)

        ctk.CTkLabel(box, text=self.tr("decoy_manage_head"), font=AppFont(weight="bold")).pack(padx=20, pady=(20, 5))
        ctk.CTkLabel(
            box, text=self.tr("decoy_manage_desc"),
            text_color="#888888", wraplength=360, justify="left",
        ).pack(padx=20, pady=(0, 15))

        def change_decoy_password():
            new_pw = self.ask_password_dialog(
                self.tr("decoy_change_title"), self.tr("decoy_change_prompt"), confirm=True,
            )
            if new_pw is None:
                return
            if verify_password(vault, new_pw):
                messagebox.showerror(self.tr("msg_error"), self.tr("decoy_err_same"), parent=box)
                return
            set_master_password(decoy_vault, new_pw)
            save_config(self.config_data)
            log_event(self.config_data, "Password Decoy Vault diganti")
            messagebox.showinfo(self.tr("msg_success"), self.tr("decoy_pw_changed"), parent=box)

        def remove_decoy():
            if not messagebox.askyesno(self.tr("msg_confirm"), self.tr("decoy_remove_confirm"), parent=box):
                return
            del self.config_data["vaults"][decoy_id]
            vault["decoy_vault_id"] = None
            save_config(self.config_data)
            log_event(self.config_data, "Decoy Vault dinonaktifkan")
            box.destroy()
            self._build_settings_view_refresh()

        btn_frame = ctk.CTkFrame(box, fg_color="transparent")
        btn_frame.pack(pady=10)
        ctk.CTkButton(btn_frame, text=self.tr("btn_change_decoy_pw"), width=170, command=change_decoy_password).pack(side="left", padx=5)
        ctk.CTkButton(
            btn_frame, text=self.tr("btn_delete_decoy"), width=150, fg_color="#8a3b3b", hover_color="#6e2f2f",
            command=remove_decoy,
        ).pack(side="left", padx=5)

    # -- security key (FIDO2) - BETA -----------------------------------------
    def open_register_security_key(self):
        if not HAS_FIDO2:
            messagebox.showerror(self.tr("msg_error"), self.tr("sk_not_installed_msg"))
            return
        vault = self.get_active_vault()
        if not self.ask_master_password(self.tr("verify_vault_title").format(name=vault.get('name'))):
            return
        if not messagebox.askyesno(self.tr("sk_register_title"), self.tr("sk_register_confirm")):
            return

        ok, result = self._run_fido2_operation(
            self.tr("sk_registering_title"), self.tr("sk_touch"),
            lambda: register_security_key(vault.get("name")),
        )
        if not ok:
            messagebox.showerror(self.tr("msg_failed"), result)
            log_event(self.config_data, f"Registrasi Security Key gagal: {result}")
            return
        vault["security_key_credential"] = result
        save_config(self.config_data)
        log_event(self.config_data, "Security Key (FIDO2) berhasil didaftarkan")
        messagebox.showinfo(self.tr("msg_success"), self.tr("sk_registered_ok"))
        self._build_settings_view_refresh()

    def open_remove_security_key(self):
        vault = self.get_active_vault()
        if not self.ask_master_password(self.tr("verify_vault_title").format(name=vault.get('name'))):
            return
        if not messagebox.askyesno(self.tr("msg_confirm"), self.tr("sk_remove_confirm")):
            return
        vault["security_key_credential"] = None
        save_config(self.config_data)
        log_event(self.config_data, "Security Key (FIDO2) dilepas dari vault")
        messagebox.showinfo(self.tr("msg_success"), self.tr("sk_removed"))
        self._build_settings_view_refresh()


def main():
    init_com_sta()

    if not HAS_CTK:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "Module not installed / Modul belum terinstall",
            "Valcanum needs the 'customtkinter' module for its interface.\n"
            "Valcanum butuh modul 'customtkinter' untuk tampilannya.\n\n"
            "Run this command in Command Prompt, then reopen the app / "
            "Jalankan perintah ini di Command Prompt lalu buka lagi aplikasinya:\n"
            "pip install customtkinter",
        )
        sys.exit(1)

    saved_config = load_config()
    apply_color_theme(saved_config.get("color_theme", "ocean-blue"))
    app = ValcanumApp()
    app.mainloop()


if __name__ == "__main__":
    main()
