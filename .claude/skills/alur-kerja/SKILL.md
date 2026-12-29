---
name: alur-kerja
description: "Alur kerja proyek Eko: pilihan model, pembagian thread, tes hemat token, review, merge, tempat kerja (cloud atau laptop), dan izin memakai server. Baca sebelum merencanakan atau mengeksekusi pekerjaan apa pun, dan saat Eko mengeluh atau mengoreksi."
---

# Alur kerja

Aturan di sini menang atas skill lain di `.claude/skills/` bila berbeda.

## Model dan thread

| Pekerjaan | Model | Effort |
| --- | --- | --- |
| Perencanaan atau analisis berat: perencanaan, bug-fixing, `improve-codebase-architecture`, grilling, `to-spec` | Opus | Medium atau High, sesuai kesulitan |
| Eksekusi dengan instruksi yang jelas, misalnya ticket atau issue | Sonnet | Medium atau High |

- Tentukan effort sebelum pekerjaan dimulai dengan menilai tingkat kesulitannya. Tugas yang cukup sulit langsung memakai High, karena mencoba Medium lalu mengulang dengan High berarti bekerja dua kali.
- Periksa model yang benar-benar dipakai sebelum eksekusi dimulai. Kalau tidak sesuai tabel, beri tahu Eko dan tunggu.
- Pertahankan model yang sama dari awal sampai akhir thread.
- Pisahkan rencana dan eksekusi: Opus menulis issue, lalu setiap eksekusi dikerjakan di thread (sesi) baru dengan Sonnet.
- Satu issue dikerjakan di satu thread. Perbaikan kecil hasil review tetap di sesi PR tersebut.
- Issue untuk eksekusi memuat: keputusan yang sudah diambil, file terkait, perintah tes, kriteria selesai, serta model dan effort. Issue yang mengubah tampilan juga menunjuk `docs/agents/ui-ticket.md` dan gambar K2 halamannya.

## Tes

- Pakai perintah tetap di `AGENTS.md` (bagian Verification Commands). Script baru hanya untuk kondisi yang tidak bisa ditangani perintah itu.
- Selama TDD, jalankan tes yang terkait saja. Sebelum membuka PR cukup `scripts/check.py fast` dan tes terkait, karena CI menjalankan semuanya.
- Laporkan hanya tes yang gagal dan ringkasannya.
- Tes di localhost (misalnya `localhost:8000`) boleh dipakai kalau lebih efisien atau lebih hemat token.
- Tes PostgreSQL dijalankan di CI. Kalau CI belum menjalankannya untuk sebuah PR, tulis di PR bahwa PostgreSQL belum diuji.

## Tempat kerja

Cloud adalah tempat kerja utama: coding, tes, dan PR dikerjakan di thread cloud, lalu hasilnya sampai ke laptop lewat `git pull`.

- Beberapa issue boleh berjalan bersamaan, masing-masing di threadnya sendiri, asal bagian kode yang diubah berbeda. Issue yang menyentuh file yang sama dikerjakan berurutan.
- Jalankan `scripts/cloud-setup.sh` di awal thread cloud, dan lagi kalau Docker mati.
- Laptop hanya untuk mencoba aplikasi (`localhost:8000`) dan pekerjaan yang butuh akun atau file di sana, misalnya `.env` dan `metadata.db`.
- Uji mode server (`check.py server`) dijalankan di CI, karena build image Docker gagal di cloud.
- Perintah GitHub memakai `gh api` (REST) dari `docs/agents/issue-tracker.md`.

## Grilling

Satu ronde: kirim semua pertanyaan sekaligus, masing-masing dengan saran jawaban.

## Review

- Perubahan yang menyentuh Credits, login, keamanan, atau migrasi: satu subagent reviewer, mencakup kedua sumbu `code-review` (Standards dan Spec).
- Perubahan lain: review sendiri.
- Perubahan tampilan: ditambah `break-ui` dan tinjauan tampilan menurut `docs/agents/ui-ticket.md`. Keduanya wajib dan hasilnya ditulis di PR.
- Audit di `rancang-tampilan` memakai satu subagent penilai, karena yang menggambar tidak menilai.

## Merge

Merge PR sendiri setelah semua CI hijau, kecuali ada temuan review yang belum selesai atau keputusan untuk Eko. Deploy ke server tidak termasuk.

## Server dan kredensial

Tanya Eko sebelum memakai server atau kredensial miliknya (SSH key, password, token), termasuk untuk pemeriksaan yang hanya membaca.

## Keluhan Eko

Jaga daftar aturan tetap pendek: gabungkan catatan yang mirip dan hapus yang usang.

Setiap hal penting yang dikeluhkan Eko dicatat di repository pada thread yang sama, tidak hanya di memory: di skill terkait bila skill itu milik proyek, atau di sini. Skill Matt Pocock (daftar di `.claude/skills/THIRD_PARTY_NOTICES.md`) adalah salinan vendor yang bisa tertimpa saat diperbarui, jadi keluhan tentang skill itu dicatat di sini. Satu baris per keluhan: apa yang terjadi, lalu aturan yang mencegahnya.

- Kandidat 3 dieksekusi Opus padahal seharusnya Sonnet, karena modelnya tidak diperiksa. → Periksa model sebelum eksekusi.
- Eksekusi diteruskan di thread desain yang panjang dan membaca ulang sekitar 250 ribu token konteks. → Eksekusi di thread baru.
- Script tes dadakan dibuat di setiap proses tes dan membengkakkan token. → Pakai perintah tes tetap.
- SSH key server dipakai tanpa bertanya lebih dulu. → Tanya Eko dulu.
