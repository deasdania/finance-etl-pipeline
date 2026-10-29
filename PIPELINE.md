# Pipeline — Setup dan Cara Kerja

Panduan operasional: cara menyiapkan pipeline dari nol, dan apa yang sebenarnya
terjadi setiap kali ia dijalankan.

`README.md` menjelaskan latar belakang dan model datanya. Dokumen ini untuk
menjalankan dan merawatnya.

---

## 1. Gambaran umum

Sumber kebenarannya adalah **callback Zahir** — satu baris JSON per aksi
pengguna (buat, ubah, hapus dokumen). Pipeline membaca callback itu dan
menurunkannya menjadi buku besar yang rapi, lalu dua lapisan distribusi
membacanya kembali untuk pelaporan manajemen.

```
central_prod                 accounting                      distribution
┌──────────────┐             ┌────────────────────┐          ┌──────────────────────┐
│callback_zahir│──ETL──────► │ 9 tabel modul      │          │ cost distribution    │
│  (JSON)      │             │ gl (buku besar)    │─────────►│ sales distribution   │
│              │             │ coa, department    │          │ basis_* (master)     │
│              │             │ activity_log       │          └──────────────────────┘
└──────────────┘             └────────────────────┘
```

Tiga database, masing-masing punya tugas jelas:

| database | isi | siapa yang menulis |
|---|---|---|
| `central_prod` | `callback_zahir` — payload mentah | Zahir (kita hanya baca) |
| `accounting` | tabel modul, `gl`, master, `activity_log` | ETL |
| `distribution` | hasil distribusi biaya & penjualan + master basis | pipeline distribusi |

Pipeline **tidak pernah menulis ke sumber**. Kalau ada yang salah di
`accounting`, jalankan ulang — semua langkahnya idempoten.

---

## 2. Setup

### 2.1 Prasyarat

- Python 3.12
- MySQL 8 (kolasi `utf8mb4_0900_ai_ci`)
- Akses baca ke database sumber, akses tulis ke dua database tujuan

### 2.2 Pasang dependensi

```bash
make install
```

Membuat `venv/` dan memasang `requirements.txt` (pandas, SQLAlchemy,
mysql-connector-python, alembic, openpyxl, pytest).

Semua perintah di dokumen ini memakai `venv/bin/python`, jadi tidak perlu
mengaktifkan virtualenv-nya lebih dulu.

### 2.3 Isi `.env`

```bash
cp .env.example .env
```

Lalu isi kredensialnya. Tiga blok yang wajib:

```ini
SOURCE_DB_NAME=central_prod      # sumber callback (read-only)
FINANCE_DB_NAME=accounting       # tujuan ETL
COST_DB_NAME=distribution        # tujuan distribusi
SOURCE_CALLBACK_TABLE=callback_zahir
```

Setelan ekstraksi inkremental (biarkan default kalau ragu):

| variabel | arti |
|---|---|
| `ETL_INCREMENTAL=1` | ambil hanya callback yang lebih baru dari watermark |
| `ETL_WATERMARK_OVERLAP_MINUTES=5` | mundur 5 menit tiap run, jaring pengaman |
| `ETL_INITIAL_DAYS=45` | jendela run pertama (saat watermark belum ada) |
| `ETL_INITIAL_SINCE` | opsional, tanggal mulai eksplisit untuk run pertama |
| `ETL_MODULES` | batasi modul yang jalan; kosong = semua sembilan |

### 2.4 Buat database dan jalankan migrasi

```sql
CREATE DATABASE accounting    CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE DATABASE distribution  CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
```

```bash
make migrate-finance   # skema accounting
make migrate-cost      # skema distribution
```

Alembic punya dua konfigurasi terpisah (`alembic/finance/`, `alembic/cost/`)
karena kedua database berevolusi sendiri-sendiri. Selalu jalankan keduanya
setelah `git pull`.

### 2.5 Verifikasi

```bash
make test                                  # 184 test, tidak menyentuh database
venv/bin/python etl_pipeline.py --last-days 1
```

Run pertama akan mengisi `coa`, `department`, lalu memproses callback dalam
jendela `ETL_INITIAL_DAYS`.

---

## 3. Cara kerja ETL

Satu run menjalankan tujuh tahap berurutan:

```
1. muat master COA  ─►  2. ekstrak callback  ─►  3. transform per dokumen
                                                        │
        7. majukan watermark ◄─ 6. perkaya gl ◄─ 5. muat ◄┘ 4. tentukan nasib dokumen
```

### Tahap 1 — Muat master COA

`transforms/coa_master.py` membaca `accounting.coa` sekali di awal run. Akun
yang disebut payload dinormalisasi terhadap master ini, karena Zahir mengirim
dua bentuk untuk akun yang sama — `account.code` = `"6924"` dan
`account.code_formatted` = `"6924-00-000"` — dan nama tampilannya bisa
tertinggal dari master saat ada rename.

### Tahap 2 — Ekstrak

Mode default (tanpa argumen) membaca `callback_zahir` sejak **watermark**
tersimpan di `accounting.etl_state`, dikurangi `ETL_WATERMARK_OVERLAP_MINUTES`.

Kalau diberi `--since` / `--until`, ia memproses jendela itu dan **tidak**
memajukan watermark — supaya backfill periode lama tidak membuat run harian
melewatkan data baru. Kalau memang ingin memajukannya, tambahkan
`--set-watermark`.

### Tahap 3 — Transform

Satu transform per modul di `transforms/`, semuanya fungsi murni: payload masuk,
daftar baris jurnal keluar. Sembilan modulnya:

`manual_journal`, `sales_invoice`, `sales_return`, `receivable_payment`,
`purchase_invoice`, `purchase_return`, `payable_payment`, `cash_in`, `cash_out`

Setiap transform menutup dengan **guard balance**: total debit satu dokumen
harus sama dengan total kreditnya, atau dokumen itu ditolak dan dicatat sebagai
`failed`. Dokumen yang gagal tidak pernah masuk setengah-setengah.

Dua aturan lintas modul yang perlu diketahui:

- **Konversi kurs.** Zahir menyatakan `line_items[]` dalam mata uang transaksi,
  tetapi `payments[].amount` sudah dalam rupiah. Semua transform berbasis line
  item mengalikan sisi barisnya dengan `exchange_rate` supaya kedua sisi setara.
  Untuk dokumen IDR kursnya 1 dan tidak ada yang berubah.
- **Selisih kurs terealisasi.** Pada pelunasan valas, A/R-A/P dilepas memakai
  **kurs saat dibukukan**, bukan kurs hari ini; selisihnya masuk 8104 (Realize
  Forex Gain) atau 9104 (Realize Forex Loss). Aturannya ada di
  `transforms/forex.py::realized_difference`, dipakai `receivable_payment` dan
  `payable_payment`.

### Tahap 4 — Tentukan nasib dokumen

Sebelum memuat, loader melihat **status terakhir** tiap dokumen di seluruh
callback-nya, lalu memutuskan:

| keadaan terakhir | tindakan |
|---|---|
| `approved` | dimuat (mengganti versi lama) |
| `draft` atau status lain | **tidak dimuat**, dan dihapus dari buku besar |
| `DELETE` | dihapus dari buku besar |
| tersalip callback lebih baru | dilewati — bukan versi milik batch ini |

Jadi buku besar hanya berisi dokumen yang **approved dan versi terakhir**.
Dokumen draft tetap terekam di `activity_log`, sehingga jejak auditnya tidak
hilang — ia hanya tidak ikut ke buku besar.

### Tahap 5 — Muat

Dua tujuan sekaligus, dalam satu transaksi per modul:

- **tabel modul** (`sales_invoice`, `cash_out`, …) — kunci bisnisnya
  `(source_id, source_line_id)`
- **`gl`** — buku besar terpadu, semua modul jadi satu, ditandai kolom `module`

Pemuatannya *replace per dokumen*, bukan append: dokumen yang direvisi di Zahir
menggantikan barisnya sendiri. Karena itu menjalankan ulang rentang yang sama
tidak pernah menggandakan data.

### Tahap 6 — Perkaya `gl`

`load/gl_reporting.py` mengisi `coa_code`, `coa_name`, dan kolom reporting di
`gl` dengan menjodohkan kode akun ke `accounting.coa`. Kunci jodohnya: buang
tanda hubung, lalu buang nol di belakang.

```
coa 1112-11-000  ->  111211
gl  111211       ->  111211     cocok
```

Akun yang tidak punya padanan dibiarkan NULL — bukan ditebak.

### Tahap 7 — Majukan watermark

Hanya pada run inkremental yang sukses. Ini yang membuat run berikutnya tahu
harus mulai dari mana.

---

## 4. Menjalankan

### Harian

```bash
venv/bin/python etl_pipeline.py
```

Tanpa argumen = inkremental dari watermark. Ini yang dipasang di penjadwal.

### Backfill satu periode

```bash
venv/bin/python etl_pipeline.py --since 2026-08-01 --until 2026-08-31
venv/bin/python etl_pipeline.py --last-days 30
```

Tidak memajukan watermark, jadi aman dijalankan kapan saja.

### Satu modul saja

```bash
ETL_MODULES=sales_invoice venv/bin/python etl_pipeline.py --since 2026-09-01
```

Berguna saat memperbaiki satu transform dan ingin memuat ulang modul itu saja.

### Membaca hasilnya

Tiap modul melaporkan satu baris ringkasan:

```
Module summary [sales_invoice]: input=1070 success=1070 failed=0 rows=3121
```

`failed > 0` berarti ada dokumen yang tidak balance atau ditolak transform.
Detailnya ikut tercetak sebagai `sample failed detail`.

---

## 5. Lapisan distribusi

Keduanya membaca `accounting`, menulis ke `distribution`, dan berdiri sendiri
dari ETL.

### 5.1 Cost distribution

Memecah biaya GL ke departemen penerima memakai tabel aturan (`basis_logic`)
dan basis bulanan (`basis_allocation` dari FTE/pendapatan).

```bash
make cost-update P=SEP-2026     # rebuild basis, impor GL, verifikasi, tulis
make cost-check  P=SEP-2026     # sama tapi read-only
make cost-close  P=SEP-2026 note="audit sign-off"
```

`make cost-update` menjalankan empat langkah berurutan. Periode yang sudah
di-`cost-close` terkunci dari penulisan sampai dibuka lagi dengan
`make cost-reopen`.

Detail metodologinya di `cost_distribution/METHODOLOGY.md`.

### 5.2 Sales distribution

Tidak memecah apa pun — penjualan milik departemen yang mengerjakannya. Yang
dilakukannya adalah me-*resolve* atribut yang dibutuhkan pelaporan grup.

```bash
make sales-dist       P=SEP-2026    # jalankan + simpan
make sales-dist-check P=SEP-2026    # dry-run
make sales-dist-seed                # isi ulang master dari workbook referensi
```

Satu baris = satu baris layanan faktur, dari `sales_invoice` (+) dan
`sales_return` (−), dibedakan kolom `type`. Atributnya berasal dari empat
master di `distribution`:

| master | menjawab |
|---|---|
| `basis_coa.income_type` | jenis pendapatan |
| `basis_location` | pihak ketiga atau intercompany, di Jerman atau bukan |
| `basis_rl` | reporting line, dari ketiga hal di atas |
| `basis_pc` | departemen, divisi, profit centre — lewat `dept_code` |

`basis_location` adalah **daftar pengecualian**, bukan sensus: kontak yang tidak
terdaftar otomatis dianggap "third parties / outside Germany".

Satu pengecualian yang mudah terlewat: faktur yang diterbitkan **kantor
perwakilan** (D07 Surabaya, D08 Medan) mengambil departemennya dari
`basis_service`, karena kantor perwakilan itu tempat, bukan profit centre.

`make sales-dist` mengganti seluruh baris periode itu, jadi aman diulang.

### 5.3 Sales detail (impor manual)

Untuk faktur yang masuk lewat workbook, bukan callback:

```bash
make sales-import FILE=sales_detail.xlsx
make sales-status                          # mana yang belum diposting
```

---

## 6. Operasi harian

### Urutan setelah `git pull`

```bash
make install
make migrate-finance
make migrate-cost
make test
```

### Kalau ada dokumen yang "hilang"

Periksa berurutan — hampir selalu berhenti di salah satu dari empat ini:

1. **Statusnya masih `draft`?** Cek `activity_log`; draft memang tidak masuk
   buku besar.
2. **Callback-nya baru masuk setelah run terakhir?** Bandingkan `created_at`
   callback dengan waktu run. Jalankan ulang.
3. **Transform-nya gagal?** Cari `failed detail` di log; biasanya guard balance.
4. **Dokumennya tersalip atau dihapus?** Lihat semua callback untuk `source_id`
   itu, urut waktu.

### Log

Ditulis ke `etl_YYYYMMDD.log` di direktori proyek. `make clean` menghapusnya
bersama `venv/`.

---

## 7. Struktur proyek

```
etl_pipeline.py          orkestrator ETL — tujuh tahap di bagian 3
transforms/              satu modul per jenis dokumen, fungsi murni
  forex.py               aturan selisih kurs terealisasi
  coa_master.py          kanonikalisasi akun terhadap accounting.coa
load/                    semua IO database
  sales_base_loader.py   upsert, supersede, delete, filter draft
  gl_loader.py           tulis ke buku besar terpadu
  gl_reporting.py        perkaya gl dari coa
  sales_distribution.py  pipeline sales distribution
models/                  definisi tabel SQLAlchemy
  finance.py             accounting
  cost_distribution.py   distribution
cost_distribution/       engine cost distribution + METHODOLOGY.md
  sales_rules.py         aturan sales distribution (murni, tanpa database)
alembic/finance/         migrasi accounting
alembic/cost/            migrasi distribution
tests/                   184 test, tidak menyentuh database
```

---

## 8. Prinsip yang dipegang

- **Gagal terbuka, bukan diam.** Dokumen yang tidak balance ditolak dan
  dilaporkan, tidak dimuat sebagian.
- **Idempoten.** Setiap langkah mengganti, bukan menambah. Jalankan ulang
  sesering yang perlu.
- **Kode lebih kuat dari nama.** Departemen dan akun dijodohkan lewat kodenya;
  nama berubah, kode tidak.
- **Database adalah acuannya.** Workbook Excel hanya referensi untuk mengisi
  master; setelah terisi, yang dibaca adalah database.
- **Transform itu murni.** Payload masuk, baris keluar, tanpa IO — sehingga bisa
  diuji tanpa database sama sekali.
