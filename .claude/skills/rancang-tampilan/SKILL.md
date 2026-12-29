---
name: rancang-tampilan
description: "Merancang tampilan baru dan membuktikannya dengan audit bernilai. Pakai saat Eko meminta gaya baru, pilihan desain, jenis halaman yang belum punya gambar K2, alur yang dirombak, atau audit UI/UX aplikasi. Pekerjaan yang mengikuti gambar K2 memakai docs/agents/ui-ticket.md."
---

# Rancang tampilan

Disesuaikan dari skill bernama sama di project ERP-JSM milik Eko. Dua aturan yang menopangnya:

- **Selera mengusulkan, audit memutuskan.** Yang Eko suka tetap dilepas bila audit menunjukkan itu menghambat pekerjaan, dan Eko diberi tahu.
- **Yang menggambar tidak menilai.**

Ambil peran dan selera dari `.claude/skills/ahli-ui-ux/SKILL.md`. Kerjakan dengan Opus, effort High.

## Pilih jalur

| Permintaan Eko | Langkah |
| --- | --- |
| Gaya baru untuk seluruh aplikasi (hanya kalau Eko memintanya; K2 sudah disetujui) | Semua |
| Jenis halaman baru atau alur dirombak di dalam gaya K2 | Semua. Pilihan berbeda susunan, bukan gaya |
| Audit yang sudah ada | 1 dan 5, lalu laporan di langkah 7. Menggambar ulang hanya kalau diminta |

Simpan brief, gambar, dan laporan di folder baru `/mnt/project-files/desain/<nama>/` sejak dibuat, karena container thread tidak bertahan.

## 1. Brief

Salin [`brief.md`](brief.md) dan isi. **Selesai bila tidak ada `<…>` tersisa dan setiap angka menyebut sumbernya.**

## 2. Riset

Pakai `ui-research` untuk melihat cara alat sejenis menyelesaikannya: minimal tiga produk (misalnya Adobe Stock Contributor, Lightroom, Shutterstock Contributor) dan satu pedoman yang berdasar data. **Selesai bila setiap pola yang diambil punya satu baris: produknya, masalah yang diselesaikan di sana, dan tempatnya di sini.**

## 3. Pilihan

Gambar dua sampai empat pilihan yang berbeda susunannya: letak menu, isi layar, tempat tindakan utama. Semua memakai layar dan data yang sama, sebagai HTML ukuran penuh yang bisa diklik. Nomor atau huruf pilihan melanjutkan yang sudah ada di `ahli-ui-ux`. Sarankan satu, lalu tanya sekali dengan kartu keputusan. "Tidak ada yang cocok" berarti catat alasannya di `ahli-ui-ux` dan ulangi langkah ini.

## 4. Gambar lengkap

Gambar pilihan itu untuk seluruh pekerjaan, karena layar yang tidak digambar biasanya menjadi temuan. **Selesai bila setiap hal berikut punya gambar, atau disebut alasan tidak perlu:**

- keadaan kosong, sedang memuat, berjalan, selesai, sebagian gagal, dan gagal semua
- satu foto dan 50 foto; nama file sangat panjang; judul dan kata kunci terpanjang
- Credits habis, kunci API ditolak, dan layanan AI sedang istirahat
- setiap dialog, menu, dan pesan setelah tindakan
- laptop 1366×860 dan HP 390×844, gelap dan terang

## 5. Audit

Satu penilai: subagent dengan konteks baru, memakai petunjuk di [`penilai.md`](penilai.md). Skill ini memang memintanya, karena yang menggambar tidak menilai. **Selesai bila laporannya berupa file, semua butir rubrik punya nilai dan alasan, dan setiap temuan punya tempat, bukti, serta prioritas.**

## 6. Perbaiki, nilai lagi

1. Perbaiki semua P0 dan P1, dan setiap P2 yang tidak punya alasan tertulis untuk dibiarkan. Uji tiap perbaikan dengan data terburuk di brief, termasuk perbaikan yang diusulkan penilai.
2. Minta penilai yang sama menilai lagi dengan daftar perubahannya. Nilai hanya bisa dibandingkan antarputaran dari penilai yang sama.

**Berhenti** bila tidak ada P0 dan P1 dan nilainya minimal 80 dari 96, bila satu putaran naik kurang dari tiga angka, atau setelah putaran ketiga. Sebutkan alasan berhentinya.

## 7. Laporan dan serah terima

Sampaikan kepada Eko dengan bahasa biasa: nilai sebelum dan sesudah, yang dilepas walaupun Eko suka beserta alasannya, yang belum bisa dilakukan aplikasi, dan yang tidak bisa dibuktikan gambar (keyboard, pembaca layar, layanan AI sungguhan). Lalu satu kartu keputusan. **Kode aplikasi menunggu persetujuan Eko.**

Setelah disetujui:

1. Perbarui `DESIGN.md`, dan simpan gambar serta sumbernya di `docs/design/`.
2. Lanjutkan dengan `to-spec` dan `to-tickets`. Perilaku yang tidak bisa dibuktikan gambar menjadi kriteria selesai pada issue yang membangunnya, dan setiap issue menunjuk `docs/agents/ui-ticket.md`.
3. Issue terakhir menilai aplikasi yang sudah jadi dengan rubrik yang sama. Sampai saat itu, nilainya milik gambar, dan laporan menyebutkannya.
