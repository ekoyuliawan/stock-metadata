# Brief: <nama>

## Yang dinilai

<Apa, dan apakah masih gambar atau sudah jadi.> Gambar: `<folder>`. Alamat halaman: `<path>`.

## Produk dan penggunanya

- Aplikasi web untuk membuat judul, kata kunci, dan kategori foto stok dengan AI, lalu mengekspornya. Istilah: `GLOSSARY.md`. Bahasa aplikasi: Inggris.
- Kontributor foto stok mengerjakan banyak file sekaligus dan memeriksa hasilnya satu per satu. Sebagian memakai Credits, sebagian memakai akun AI sendiri. Admin mengatur layanan AI, pengguna, dan catatan.
- Pekerjaan yang dilayani rancangan ini: <tiap tugas, langkahnya, dan jumlah file yang wajar>.
- Dibuat dengan Jinja dan Alpine, tanpa framework komponen.
- Yang Eko minta, suka, dan tolak: <baris yang berlaku dari `ahli-ui-ux`>.

## Layar

1366×860 dan 390×844, gelap dan terang; juga 1920 px, 320 px, dan zoom 200%.

## Data terburuk

<Batas panjang dan jumlah dari `scripts/demo_data.py --worst`, `app/schemas/`, dan `app/models/`: nama file, judul, kata kunci, email, nama Provider dan Model, Credits, Item per Batch.> Juga: tidak ada data sama sekali, dan tepat satu.

## Rubrik (96)

Nilai 0 sampai 4: 4 benar-benar unggul, 3 baik dengan celah kecil, 2 sebagian, 1 lemah, 0 tidak ada. Gambar tidak bisa membuktikan perilaku: nilai yang dirancang, dan tulis yang belum ada sebagai temuan.

**Nielsen (40):** sepuluh heuristik menurut `.claude/skills/impeccable/reference/critique-rubric.md`.

**Aplikasi (36):**

| | Segi | Yang ditanyakan |
| --- | --- | --- |
| S1 | Alur utama | Dari menaruh file sampai mengekspor hasil: jumlah langkah, dan apakah langkah berikutnya selalu jelas |
| S2 | Memeriksa hasil | Foto dan metadata terlihat bersama; memperbaiki, menyalin, dan pindah foto cepat |
| S3 | Banyak file | 50 Item: menemukan yang gagal atau perlu diperiksa, dan bertindak atas beberapa sekaligus |
| S4 | Status dan gagal | Yang berjalan, selesai, gagal, dan istirahat terbaca, dan pengguna tahu cara melanjutkan |
| S5 | Biaya dan kunci | Credits yang akan dan sudah dipakai jelas; memasang kunci API bisa dilakukan orang awam |
| S6 | Kata | Mudah bagi orang yang bukan programmer, tanpa istilah teknis di tampilan pertama |
| S7 | Rasa | Premium, berwarna, kaya ikon, ringkas; jelas alat metadata foto, bukan game atau template |
| S8 | HP | Semua tugas selesai di 390 px dengan sasaran sentuh minimal 44 px |
| S9 | Aksesibilitas | WCAG 2.2 AA: kontras, keyboard, fokus, label, zoom 200% |

**Teknis (20):** aksesibilitas, kinerja, tema, tampilan responsif, dan keutuhan implementasi menurut `.claude/skills/impeccable/reference/audit.md`.
