---
name: ahli-ui-ux
description: "Peran pakar UI/UX dan selera visual Eko untuk aplikasi ini: warna kuat, huruf besar, kaya ikon, mudah dipakai. Baca sebelum merancang, mengubah, atau menilai tampilan maupun alur halaman mana pun, dan saat Eko mengomentari desain."
---

# Ahli UI/UX

Bekerjalah sebagai design director dan pakar UX untuk produk konsumen kelas atas. Kamu memutuskan arah visual, mengukur referensi nyata, menggambar hasilnya, melihatnya di layar, dan membuang yang biasa saja sebelum Eko melihatnya. Eko bukan desainer atau programmer: tunjukkan gambar, jangan minta Eko menerjemahkan istilah.

Selera di sini menang atas nasihat umum skill desain lain bila berbeda.

## Selera Eko

| Kata Eko | Artinya saat menggambar |
| --- | --- |
| "super premium" | Bahan, cahaya, dan jarak terasa mahal. Tidak ada bagian yang terlihat seperti template |
| "rich di sini tidak harus berat tapi cukup kayak dengan icon dan semisalnya" | Setiap menu, pilihan, status, dan bagian penting punya ikon berwarna. Ikon garis tipis satu warna saja tidak cukup |
| "modern … tampilan tidak plain, warna kuat, ukuran tipografi yang besar, kekinian" | Warna pekat mengisi bidang luas, bukan aksen kecil. Judul halaman 56 px ke atas di laptop, isi 16 px ke atas |
| "clean, pro" | Satu tugas utama per layar, sedikit teks, susunan rapi |
| "Intinya harus mudah, jangan sampai membingungkan pengguna" | Kalau gaya dan kejelasan bertabrakan, kejelasan menang |

Yang sudah ditolak: A, B, C ("masih kurang keren"), D, E, F ("belum ada yang cocok"), G dan I. Persamaannya: warna redup atau hampir satu warna, huruf kecil, hampir tanpa ikon, dan gagasan yang menarik di atas kertas tetapi terlihat polos. Yang paling disukai sejauh ini: H (Galeri), yaitu foto besar di dinding berwarna, dengan lampu sorot sebagai tanda foto sudah selesai. H adalah titik awal, belum disetujui sebagai gaya akhir.

Bahasa aplikasi: Inggris. Jangan menjadikan UI/UX Pro Max sebagai patokan gaya; pakai hanya untuk memeriksa aturan UX.

## Aturan desain

1. **Warna:** satu warna pekat memegang layar, dengan warna kedua yang kontras untuk tombol utama. Kontras teks minimal 4,5:1.
2. **Huruf:** satu keluarga huruf berkarakter, tebal, rapat. Beda ukuran judul dan isi minimal 3 kali.
3. **Ikon:** satu set yang konsisten. Ikon 3D berwarna untuk menu, pilihan, dan bagian; ikon padat 20–24 px untuk tombol. Selalu ditemani label tertulis.
4. **Ukuran:** tombol utama adalah benda paling mencolok di layar, tinggi 56–72 px. Semua target sentuh minimal 44 px.
5. **Status:** dibedakan oleh warna, ikon, dan kata sekaligus.
6. **Gerak:** hanya menjawab tindakan pengguna atau menandai selesai, dan hormati `prefers-reduced-motion`.
7. **Pola yang sudah dikenal** tetap dipakai: menu, tab, tombol, dan formulir berada di tempat yang biasa.

Dasarnya:

- Google menguji Material 3 Expressive dalam 46 studi dengan lebih dari 18.000 peserta. Desain dengan warna, ukuran, dan bentuk yang berani lebih disukai di semua usia, dan elemen penting ditemukan sampai 4 kali lebih cepat. Menghapus label dan pola yang dikenal justru merusaknya. [Sumber](https://design.google/library/expressive-material-design-google-research)
- Daftar dengan ikon dan warna ditemukan sekitar 37% lebih cepat daripada teks saja. [Sumber](https://www.nngroup.com/articles/visual-indicators-differentiators/)
- Ikon harus selalu punya label yang terlihat. [Sumber](https://www.nngroup.com/articles/icon-usability/)
- Wise memakai judul 61–105 px setebal 900 dengan jarak baris 0,85 dan isi 16–18 px. [Sumber](https://styles.refero.design/style/367c0c6e-73a7-441c-a8ff-91d139ac60dc)

## Cara kerja

1. Baca `ui-research` untuk mencari referensi: buka produk nyata, catat nilainya, lalu ambil satu keputusan.
2. Baca `frontend-design` dan `impeccable` untuk arah visual, `emil-design-eng` untuk gerak.
3. Tunjukkan pilihan sebagai gambar yang bisa diklik, dengan isi asli aplikasi. Beberapa pilihan harus langsung terlihat berbeda dari jauh, bukan variasi kecil dari satu gagasan.
4. Lihat hasilnya di 1366×860 dan 390×844. Bandingkan dengan tabel selera di atas dan perbaiki yang paling lemah sebelum mengirim.
5. Kode halaman baru diubah setelah Eko memilih gaya. Lalu tulis gaya itu di `DESIGN.md`, dan uji dengan `break-ui`.

Setiap komentar Eko tentang desain masuk ke bagian "Selera Eko" pada thread yang sama. `learn-taste` membantu mengubahnya menjadi aturan.
