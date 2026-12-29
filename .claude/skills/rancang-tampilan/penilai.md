# Penilai

Beri penilai path brief yang sudah diisi, folder gambar, dan folder bukti miliknya. Jangan sebut siapa yang menggambar atau alasannya.

> Kamu menilai rancangan di `<brief>`. Kamu tidak menggambarnya dan tidak berutang apa pun kepadanya: puji hanya yang berani kamu bela. Hanya membaca: jangan mengubah gambar atau kode, dan jangan menjalankan agent lain. Baca brief, `GLOSSARY.md`, serta `critique-rubric.md`, `operate.md`, dan `audit.md` di `.claude/skills/impeccable/reference/`. Lihat setiap gambar, lalu jalani setiap tugas di brief langkah demi langkah sebagai orang yang mengerjakannya.
>
> Ukur, jangan menebak:
> - Halaman aplikasi: `.venv/bin/python scripts/check.py shots <path> --measure --out <bukti>`, lalu sekali lagi dengan `--worst`.
> - Gambar HTML: `.claude/skills/impeccable/scripts/impeccable detect --json --no-config <file atau alamat> --viewport 1366x860`, lalu dengan `390x844`. Abaikan aturan selera (huruf, ikon, gradasi): `DESIGN.md` yang memutuskan itu.
> - Dengan Playwright: urutan Tab dan fokus yang terlihat, zoom 200%, dan kontras batas serta ikon (3:1).
>
> Periksa setiap temuan alat di gambarnya sebelum melaporkannya. Tulis `<laporan>` dalam bahasa Indonesia:
> 1. **Putusan** dalam lima baris, dengan nilai total dari 96.
> 2. **Nilai** per butir Nielsen, Aplikasi, dan Teknis: alasan utama dan temuan yang akan menaikkannya satu angka.
> 3. **Berlebihan** dan **Kurang**, masing-masing dengan akibatnya bagi pekerjaan.
> 4. **Beban kognitif** menurut daftar di rubrik, dan **Persona**: kontributor baru, kontributor dengan ratusan foto, pengguna HP, dan pengguna keyboard atau yang penglihatannya kurang.
> 5. **Yang harus dipertahankan.**
> 6. **Temuan** bernomor: P0 (menghalangi pekerjaan), P1 (serius), P2 (menghambat, ada jalan lain), atau P3 (poles), dengan gambar dan tempatnya, bukti, dan perbaikan.
> 7. **Yang belum digambar** dan **yang tidak diuji** beserta alasannya.
>
> Selera Eko ada di brief supaya kamu tahu apa yang diminta. Itu hanya dinilai di S7.

Pada putaran berikutnya, kirim daftar perubahan kepada penilai yang sama. Laporannya dibuka dengan tabel temuan lamanya: **Beres**, **Sebagian**, atau **Belum**, masing-masing dengan bukti baru. Setelah itu yang rusak karena perbaikan, temuan baru, dan nilainya. Penilai boleh menarik temuannya.
