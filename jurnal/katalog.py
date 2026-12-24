"""Katalog "tempat publish" jurnal: alamat beranda jurnal OJS beserta instalasinya.

Dipakai untuk mencari artikel langsung lewat fitur cari bawaan tiap jurnal, tanpa mesin pencari. Katalog diisi
otomatis dari hasil pencarian (plus jurnal lain di instalasi yang sama), dari impor daftar jurnal DOAJ, dan manual.
Disimpan di Supabase (Postgres via supabase-py).
"""

import csv
import io
import json
import math
import os
import re
import time
from collections import defaultdict
from urllib.parse import urlparse

from supabase import Client, create_client

from jurnal.padanan import kelompok_konsep, penanda_bidang
from jurnal.relevansi import kata_penting

URL_CSV_DOAJ = "https://doaj.org/csv"  # dump resmi semua jurnal DOAJ; API pencariannya dibatasi 1.000 rekaman
BLOKIR_DETIK = 24 * 3600
TTL_CACHE = 24 * 3600  # detik halaman hasil pencarian OJS disimpan
GAGAL_MAKS = 3  # jurnal/instalasi yang gagal dihubungi berturut-turut sebanyak ini dilewati
_MAKS_KATA_KUNCI = 60

# OJS dengan index.php: .../index.php/<jurnal>/... ; segmen "index" berarti tingkat situs, bukan jurnal.
_OJS_INDEX = re.compile(r"^(?P<dasar>https?://[^?#]*?/index\.php)/(?P<jurnal>[^/?#]+)", re.I)
# Rute halaman OJS yang bisa menempel di belakang alamat jurnal (URL ringkas tanpa index.php).
_RUTE_OJS = re.compile(
    r"/(?:article|issue|about|announcement|search|login|user|information|index|navigationMenu|libraryFiles"
    r"|catalog|submissions|editorialTeam|gateway|oai|help|statistics)(?:/.*)?$",
    re.I,
)
_BAHASA = re.compile(r"(?<=[^/])/[a-z]{2}(?:_[A-Z]{2})?$")


def beranda_jurnal(url: str) -> str | None:
    """Alamat beranda jurnal dari URL apa pun di situsnya (beranda, artikel, galley, /about, ...).

    None bila URL tidak valid atau menunjuk tingkat situs OJS (`.../index.php/index`).
    """
    url = (url or "").strip()
    if not url:
        return None
    if not re.match(r"https?://", url, re.I):
        url = "https://" + url
    alamat = urlparse(url)
    if not re.fullmatch(r"[\w-]+(?:\.[\w-]+)+(?::\d{1,5})?", alamat.netloc):
        return None  # bukan nama host (mis. teks biasa, "https://", atau host tanpa domain)
    url = f"{alamat.scheme.lower()}://{alamat.netloc.lower()}{alamat.path}".rstrip("/")
    if cocok := _OJS_INDEX.match(url):
        return None if cocok["jurnal"].lower() == "index" else f"{cocok['dasar']}/{cocok['jurnal']}"
    url = _RUTE_OJS.sub("", url)
    if urlparse(url).path.count("/") >= 2:
        url = _BAHASA.sub("", url)  # mis. .../jistr/en -> .../jistr
    return url.rstrip("/")


def dasar_instalasi(beranda: str) -> str:
    """Alamat instalasi OJS tempat jurnal itu berada: `.../index.php`, atau bagian sebelum segmen jurnal."""
    if "/index.php/" in beranda:
        return beranda.split("/index.php/", 1)[0] + "/index.php"
    alamat = urlparse(beranda)
    jalur = alamat.path.rstrip("/")
    induk = jalur.rsplit("/", 1)[0] if jalur.count("/") >= 1 and jalur else ""
    return f"{alamat.scheme}://{alamat.netloc}{induk}"


def _token(nama: str | None, kata_kunci: list[str]) -> str:
    return " ".join(kata_penting(" ".join([nama or "", *kata_kunci])))


def _chunked(seq, size: int = 500):
    seq = list(seq)
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


class Katalog:
    """`jam` bisa diganti (mis. jam palsu) untuk pengujian."""

    def __init__(
        self,
        lokasi=None,
        jam=time.time,
        url: str | None = None,
        key: str | None = None,
    ):
        supabase_url = (url or os.environ.get("SUPABASE_URL") or "").strip()
        supabase_key = (
            key
            or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
            or os.environ.get("SUPABASE_ANON_KEY")
            or ""
        ).strip()
        if not supabase_url or not supabase_key:
            raise RuntimeError("SUPABASE_URL dan SUPABASE_ANON_KEY (atau SUPABASE_SERVICE_ROLE_KEY) wajib diatur.")
        self._sb: Client = create_client(supabase_url, supabase_key)
        self._jam = jam

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def tambah(
        self, url: str, nama: str | None = None, kata_kunci=(), sumber: str = "manual"
    ) -> tuple[str | None, bool]:
        """Tambahkan atau perbarui jurnal. Hasil: (beranda ternormalisasi, apakah jurnal baru)."""
        beranda = beranda_jurnal(url)
        if not beranda:
            return None, False
        dasar = dasar_instalasi(beranda)
        sekarang = float(self._jam())
        nama = " ".join((nama or "").split()) or None
        kata_baru = [k.strip() for k in kata_kunci if k and k.strip()]

        self._sb.table("instalasi").upsert(
            {"dasar": dasar, "diperbarui": sekarang},
            on_conflict="dasar",
            ignore_duplicates=True,
        ).execute()

        res = (
            self._sb.table("jurnal")
            .select("id, nama, kata_kunci")
            .eq("beranda", beranda)
            .limit(1)
            .execute()
        )
        rows = res.data or []
        if rows:
            row = rows[0]
            nama_akhir = row.get("nama") or nama
            kata_lama = [k for k in (row.get("kata_kunci") or "").split(" ; ") if k]
            kata = list(dict.fromkeys(kata_lama + kata_baru))[:_MAKS_KATA_KUNCI]
            self._sb.table("jurnal").update(
                {
                    "nama": nama_akhir,
                    "kata_kunci": " ; ".join(kata),
                    "token": _token(nama_akhir, kata),
                }
            ).eq("id", row["id"]).execute()
            return beranda, False

        kata = list(dict.fromkeys(kata_baru))[:_MAKS_KATA_KUNCI]
        self._sb.table("jurnal").insert(
            {
                "beranda": beranda,
                "dasar": dasar,
                "nama": nama,
                "kata_kunci": " ; ".join(kata),
                "token": _token(nama, kata),
                "sumber": sumber,
                "ditambah": sekarang,
            }
        ).execute()
        return beranda, True

    def tambah_banyak(self, data, sumber: str) -> dict:
        """`data`: iterabel (url, nama, kata_kunci). Diproses per batch agar aman di cloud."""
        hasil = {"baru": 0, "diperbarui": 0, "dilewati": 0}
        sekarang = float(self._jam())
        items = []
        for url, nama, kata_kunci in data:
            beranda = beranda_jurnal(url)
            if not beranda:
                hasil["dilewati"] += 1
                continue
            dasar = dasar_instalasi(beranda)
            nama_bersih = " ".join((nama or "").split()) or None
            kata = list(dict.fromkeys([k.strip() for k in kata_kunci if k and k.strip()]))[:_MAKS_KATA_KUNCI]
            items.append((beranda, dasar, nama_bersih, kata))

        if not items:
            return hasil

        # Upsert instalasi unik dulu
        instalasi_rows = [{"dasar": d, "diperbarui": sekarang} for d in {it[1] for it in items}]
        for batch in _chunked(instalasi_rows, 500):
            self._sb.table("instalasi").upsert(batch, on_conflict="dasar", ignore_duplicates=True).execute()

        # Ambil jurnal yang sudah ada untuk menentukan baru vs diperbarui
        beranda_unik = list({it[0] for it in items})
        existing = {}
        for batch in _chunked(beranda_unik, 300):
            res = self._sb.table("jurnal").select("id, beranda, nama, kata_kunci").in_("beranda", batch).execute()
            for r in res.data or []:
                existing[r["beranda"]] = r

        to_insert = []
        to_update = []
        for beranda, dasar, nama_bersih, kata in items:
            if beranda in existing:
                row = existing[beranda]
                nama_akhir = row.get("nama") or nama_bersih
                kata_lama = [k for k in (row.get("kata_kunci") or "").split(" ; ") if k]
                gabung = list(dict.fromkeys(kata_lama + kata))[:_MAKS_KATA_KUNCI]
                to_update.append(
                    {
                        "id": row["id"],
                        "beranda": beranda,
                        "dasar": dasar,
                        "nama": nama_akhir,
                        "kata_kunci": " ; ".join(gabung),
                        "token": _token(nama_akhir, gabung),
                        "sumber": row.get("sumber") or sumber,
                    }
                )
                hasil["diperbarui"] += 1
            else:
                to_insert.append(
                    {
                        "beranda": beranda,
                        "dasar": dasar,
                        "nama": nama_bersih,
                        "kata_kunci": " ; ".join(kata),
                        "token": _token(nama_bersih, kata),
                        "sumber": sumber,
                        "ditambah": sekarang,
                    }
                )
                hasil["baru"] += 1

        for batch in _chunked(to_insert, 500):
            self._sb.table("jurnal").upsert(batch, on_conflict="beranda", ignore_duplicates=True).execute()
        for row in to_update:
            row_id = row.pop("id")
            self._sb.table("jurnal").update(row).eq("id", row_id).execute()

        return hasil

    def jumlah_jurnal(self) -> int:
        res = self._sb.table("jurnal").select("id", count="exact").limit(1).execute()
        return int(res.count or 0)

    def jurnal(self, beranda: str) -> dict | None:
        res = (
            self._sb.table("jurnal")
            .select("beranda, dasar, nama, sumber, status, jumlah_temuan")
            .eq("beranda", beranda)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    def instalasi(self, dasar: str) -> dict | None:
        res = (
            self._sb.table("instalasi")
            .select("dasar, cari_situs, status, blokir_sampai, dicek_tetangga")
            .eq("dasar", dasar)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    def pilih(self, token_kueri: set[str], n: int = 100) -> list[dict]:
        """Jurnal paling sesuai untuk kueri: cocok konsep (dengan padanan), cocok bidang, dan riwayat temuan."""
        kelompok = kelompok_konsep(token_kueri)
        penanda = penanda_bidang(token_kueri)
        riwayat = defaultdict(int)
        if token_kueri:
            res_r = (
                self._sb.table("riwayat")
                .select("jurnal_id, temuan")
                .in_("kata", list(token_kueri))
                .execute()
            )
            for r in res_r.data or []:
                riwayat[r["jurnal_id"]] += int(r.get("temuan") or 0)

        sekarang = float(self._jam())
        res_j = (
            self._sb.table("jurnal")
            .select("id, beranda, dasar, nama, token, jumlah_temuan, status, gagal_berturut")
            .neq("status", "bukan_ojs")
            .lt("gagal_berturut", GAGAL_MAKS)
            .execute()
        )
        res_i = (
            self._sb.table("instalasi")
            .select("dasar, cari_situs, status, gagal_berturut, blokir_sampai")
            .neq("status", "bukan_ojs")
            .lt("gagal_berturut", GAGAL_MAKS)
            .lte("blokir_sampai", sekarang)
            .execute()
        )
        inst_map = {r["dasar"]: r.get("cari_situs") for r in (res_i.data or [])}

        baris = []
        for r in res_j.data or []:
            dasar = r["dasar"]
            if dasar not in inst_map:
                continue
            kata = set((r.get("token") or "").split())
            jid = r["id"]
            temuan = int(r.get("jumlah_temuan") or 0)
            baris.append(
                (
                    jid,
                    r["beranda"],
                    dasar,
                    r.get("nama"),
                    temuan,
                    inst_map[dasar],
                    [bool(k & kata) for k in kelompok],
                    bool(penanda & kata),
                )
            )

        df = [sum(b[6][i] for b in baris) for i in range(len(kelompok))]
        bobot = [1 + math.log((len(baris) + 1) / (d + 1)) for d in df]
        calon = []
        for jid, beranda, dasar, nama, temuan, cari_situs, cocok, cocok_bidang in baris:
            relevan = (
                2.0 * sum(w for w, c in zip(bobot, cocok) if c)
                + (1.5 if cocok_bidang else 0.0)
                + 2.0 * min(riwayat[jid], 3)
            )
            if relevan > 0:
                nilai = relevan + 0.3 * math.log1p(temuan)
                calon.append(
                    (
                        nilai,
                        temuan,
                        -jid,
                        {"beranda": beranda, "dasar": dasar, "nama": nama, "cari_situs": cari_situs},
                    )
                )
        calon.sort(key=lambda c: c[:3], reverse=True)
        return [c[3] for c in calon[:n]]

    def catat_temuan(self, temuan_per_beranda: dict[str, int], token_kueri: set[str]) -> None:
        """Catat jurnal yang memberi hasil untuk kata-kata kueri ini, supaya pencarian serupa memilihnya lagi."""
        sekarang = float(self._jam())
        for beranda, jumlah in temuan_per_beranda.items():
            if jumlah <= 0:
                continue
            res = self._sb.table("jurnal").select("id, jumlah_temuan").eq("beranda", beranda).limit(1).execute()
            if not res.data:
                continue
            row = res.data[0]
            jid = row["id"]
            temuan_baru = int(row.get("jumlah_temuan") or 0) + int(jumlah)
            self._sb.table("jurnal").update(
                {
                    "jumlah_temuan": temuan_baru,
                    "status": "ok",
                    "gagal_berturut": 0,
                    "terakhir_dicari": sekarang,
                }
            ).eq("id", jid).execute()

            for kata in token_kueri:
                res_r = (
                    self._sb.table("riwayat")
                    .select("temuan")
                    .eq("jurnal_id", jid)
                    .eq("kata", kata)
                    .limit(1)
                    .execute()
                )
                total_kata = int(jumlah) + (int(res_r.data[0]["temuan"]) if res_r.data else 0)
                self._sb.table("riwayat").upsert(
                    {"jurnal_id": jid, "kata": kata, "temuan": total_kata},
                    on_conflict="jurnal_id,kata",
                ).execute()

    def tandai_jurnal(self, beranda: str, status: str) -> None:
        """`ok` (berhasil dicari), `bukan_ojs`, atau `gagal` (gagal berturut-turut 3x membuatnya dilewati)."""
        if status == "gagal":
            res = self._sb.table("jurnal").select("gagal_berturut").eq("beranda", beranda).limit(1).execute()
            if res.data:
                gagal = int(res.data[0].get("gagal_berturut") or 0) + 1
                self._sb.table("jurnal").update({"gagal_berturut": gagal}).eq("beranda", beranda).execute()
        else:
            self._sb.table("jurnal").update(
                {
                    "status": status,
                    "gagal_berturut": 0,
                    "terakhir_dicari": float(self._jam()),
                }
            ).eq("beranda", beranda).execute()

    def tandai_instalasi(
        self, dasar: str, *, status: str | None = None, cari_situs: bool | None = None
    ) -> None:
        """`status`: `ok`, `bukan_ojs`, `diblokir`, atau `gagal`."""
        sekarang = float(self._jam())
        self._sb.table("instalasi").upsert(
            {"dasar": dasar, "diperbarui": sekarang},
            on_conflict="dasar",
            ignore_duplicates=True,
        ).execute()
        if status == "gagal":
            res = self._sb.table("instalasi").select("gagal_berturut").eq("dasar", dasar).limit(1).execute()
            if res.data:
                gagal = int(res.data[0].get("gagal_berturut") or 0) + 1
                self._sb.table("instalasi").update({"gagal_berturut": gagal}).eq("dasar", dasar).execute()
        elif status:
            blokir = sekarang + BLOKIR_DETIK if status == "diblokir" else 0.0
            self._sb.table("instalasi").update(
                {
                    "status": status,
                    "blokir_sampai": blokir,
                    "gagal_berturut": 0,
                    "diperbarui": sekarang,
                }
            ).eq("dasar", dasar).execute()
        if cari_situs is not None:
            self._sb.table("instalasi").update({"cari_situs": int(cari_situs)}).eq("dasar", dasar).execute()

    def ambil_cache(self, url: str, ttl: float = TTL_CACHE) -> list[dict] | None:
        res = self._sb.table("cache_ojs").select("dibuat, hasil").eq("url", url).limit(1).execute()
        if not res.data:
            return None
        row = res.data[0]
        if self._jam() - float(row["dibuat"]) < ttl:
            return json.loads(row["hasil"])
        return None

    def simpan_cache(self, url: str, hasil: list[dict]) -> None:
        self._sb.table("cache_ojs").upsert(
            {
                "url": url,
                "dibuat": float(self._jam()),
                "hasil": json.dumps(hasil, ensure_ascii=False),
            },
            on_conflict="url",
        ).execute()

    def jurnal_di_host(self, host: str) -> list[dict]:
        """Jurnal di katalog yang berada di host ini (untuk mode fokus situs)."""
        host = host.lower().removeprefix("www.")
        res_j = self._sb.table("jurnal").select("beranda, dasar, nama").execute()
        res_i = self._sb.table("instalasi").select("dasar, cari_situs").execute()
        inst_map = {r["dasar"]: r.get("cari_situs") for r in (res_i.data or [])}
        hasil = []
        for r in res_j.data or []:
            beranda = r["beranda"]
            if urlparse(beranda).netloc.lower().removeprefix("www.") == host:
                dasar = r["dasar"]
                hasil.append(
                    {
                        "beranda": beranda,
                        "dasar": dasar,
                        "nama": r.get("nama"),
                        "cari_situs": inst_map.get(dasar),
                    }
                )
        return hasil

    def instalasi_untuk_tetangga(self, batas: int) -> list[str]:
        """Instalasi yang terbukti relevan dan belum pernah dicek daftar jurnalnya."""
        sekarang = float(self._jam())
        res_i = (
            self._sb.table("instalasi")
            .select("dasar, diperbarui")
            .eq("dicek_tetangga", 0)
            .neq("status", "bukan_ojs")
            .lt("gagal_berturut", GAGAL_MAKS)
            .lte("blokir_sampai", sekarang)
            .order("diperbarui", desc=True)
            .limit(batas * 3)
            .execute()
        )
        calon_dasar = [r["dasar"] for r in (res_i.data or [])]
        if not calon_dasar:
            return []

        res_j = (
            self._sb.table("jurnal")
            .select("dasar, jumlah_temuan, sumber")
            .in_("dasar", calon_dasar)
            .execute()
        )
        relevan = {
            r["dasar"]
            for r in (res_j.data or [])
            if int(r.get("jumlah_temuan") or 0) > 0 or r.get("sumber") in ("otomatis", "manual")
        }
        return [d for d in calon_dasar if d in relevan][:batas]

    def tandai_tetangga_dicek(self, dasar: str) -> None:
        self._sb.table("instalasi").update({"dicek_tetangga": float(self._jam())}).eq("dasar", dasar).execute()

    def statistik(self) -> dict:
        res_j = self._sb.table("jurnal").select("sumber, status, jumlah_temuan").execute()
        res_i = self._sb.table("instalasi").select("blokir_sampai").execute()
        sekarang = float(self._jam())

        per_sumber = defaultdict(int)
        per_status = defaultdict(int)
        pernah_hasil = 0
        for r in res_j.data or []:
            per_sumber[r.get("sumber") or ""] += 1
            per_status[r.get("status") or ""] += 1
            if int(r.get("jumlah_temuan") or 0) > 0:
                pernah_hasil += 1

        diblokir = sum(1 for r in (res_i.data or []) if float(r.get("blokir_sampai") or 0) > sekarang)
        return {
            "jurnal": len(res_j.data or []),
            "instalasi": len(res_i.data or []),
            "per_sumber": dict(per_sumber),
            "per_status": dict(per_status),
            "pernah_memberi_hasil": pernah_hasil,
            "instalasi_diblokir": diblokir,
        }

    def daftar(self, cari: str | None = None, batas: int = 50) -> list[dict]:
        q = self._sb.table("jurnal").select("nama, beranda, sumber, status, jumlah_temuan")
        if cari:
            pola = f"%{cari}%"
            q = q.or_(f"nama.ilike.{pola},beranda.ilike.{pola},kata_kunci.ilike.{pola}")
        res = q.order("jumlah_temuan", desc=True).order("ditambah", desc=True).limit(batas).execute()
        return res.data or []


def baca_csv_doaj(teks: str, negara: str = "Indonesia") -> list[tuple[str, str, list[str]]]:
    """Baris (url, nama, kata kunci) jurnal dari dump CSV DOAJ untuk satu negara penerbit."""
    data = []
    for baris in csv.DictReader(io.StringIO(teks)):
        if (baris.get("Country of publisher") or "").strip() != negara:
            continue
        kata = [k.strip() for k in (baris.get("Keywords") or "").split(",")]
        kata += [s.strip() for s in re.split(r"[|:]", baris.get("Subjects") or "")]
        if alternatif := (baris.get("Alternative title") or "").strip():
            kata.append(alternatif)
        data.append(((baris.get("Journal URL") or "").strip(), (baris.get("Journal title") or "").strip(), kata))
    return data


def impor_doaj(katalog: Katalog, lapor=lambda pesan: None, teks_csv: str | None = None) -> dict:
    """Impor jurnal Indonesia dari dump CSV resmi DOAJ (sekali unduh ±25 MB). Aman diulang untuk pembaruan."""
    if teks_csv is None:
        from curl_cffi import requests as curl

        lapor("Mengunduh daftar jurnal DOAJ (±25 MB)...")
        jawaban = curl.get(URL_CSV_DOAJ, impersonate="chrome", timeout=300, allow_redirects=True)
        if jawaban.status_code != 200:
            raise RuntimeError(f"Gagal mengunduh CSV DOAJ: HTTP {jawaban.status_code}")
        teks_csv = jawaban.content.decode("utf-8-sig")
    data = baca_csv_doaj(teks_csv)
    lapor(f"Menyimpan {len(data)} jurnal Indonesia ke katalog...")
    return {"jurnal_indonesia": len(data), **katalog.tambah_banyak(data, "doaj")}
