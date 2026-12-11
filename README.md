# Agentlar qarzdorligi

Agentlar bo'yicha mijozlar qarzini bitta joyda ko'rsatadigan dashboard. Ma'lumot SalesDoc (rafiq, garnier) va
Linko'dan avtomatik olinadi (faqat o'qiladi — saytlardagi ma'lumot o'zgarmaydi), har 15 daqiqada yangilanadi.

- **Admin** — hamma qarzni ko'radi, akkauntlar, manbalar va sozlamalarni boshqaradi.
- **Agent** — faqat o'ziga biriktirilgan agent nomlari bo'yicha mijozlarni ko'radi, "To'lov oldim" kiritadi.
- **Dostavshik** — tanlangan agentlar va hududlar bo'yicha mijozlarni ko'radi.

Agent kiritgan to'lov "Kutilmoqda" holatida turadi: admin qabul qiladi yoki saytda mijoz qarzi shu summaga
kamaysa — avtomatik tasdiqlanadi. Bir mijozda bir nechta agent bo'lsa, kutilayotgan summa faqat to'lov kiritilgan
agent qatorida ko'rinadi (ikki marta sanalmaydi).

## Ishga tushirish (kompyuterda)

Kerak: Python 3.10 yoki yangiroq.

- Windows: `ishga_tushirish.bat` ni ikki marta bosing — brauzerda http://localhost:8090 ochiladi.
- Yoki qo'lda: `pip install -r requirements.txt`, keyin `python server.py`.

Birinchi ochilganda bosh admin akkaunti yaratiladi. Keyin **Admin panel → Manbalar** bo'limida SalesDoc va Linko
login/parolini kiriting va "Hozir yangilash"ni bosing.

## Ma'lumotlar qayerda

Hammasi `data/` papkasida: `data/app.db` (baza) va `data/backups/` (har kuni avtomatik nusxa, oxirgi 14 kun).
Bazada sayt parollari, Telegram bot tokeni va mijozlar ma'lumoti bor, shuning uchun `data/` papkasi GitHub'ga yuklanmaydi
(`.gitignore`) — uni hech kimga yubormang.

Sayt parollari va bot tokeni bazada **shifrlangan**. Kalit — `data/secret.key` (birinchi ishga tushganda o'zi
yaratiladi). Bazani boshqa kompyuter yoki serverga ko'chirsangiz, `secret.key`ni ham birga ko'chiring. Kalit
yo'qolsa, mijozlar va tarix joyida qoladi, faqat parollar va tokenni Admin panelda qayta kiritish kerak bo'ladi
(sahifa buni o'zi aytadi).

Bazani avvalgi kunga qaytarish: serverni to'xtatib,
`data/app.db-wal` va `data/app.db-shm` fayllarini o'chiring va `data/backups/app-YYYY-MM-DD.db` faylini
`data/app.db` nomi bilan uning o'rniga qo'ying.

## GitHub'ga joylash

Proyekt allaqachon git'da (o'zgarishlar tarixi bilan). GitHub'da bo'sh repository oching, keyin:

```
git remote add origin https://github.com/<akkaunt>/<repo>.git
git push -u origin main
```

## Serverga (Railway) joylash

`Dockerfile` tayyor. Muhim:

1. Xizmatga **Volume** ulang (Mount path: `/data`). Ulanmasa, har deploydan keyin akkauntlar, parollar va
   qarz ma'lumotlari o'chib ketadi (admin sahifasida qizil ogohlantirish chiqadi).
2. Deploydan keyin **darhol** saytni ochib, admin akkauntini yarating: baza bo'sh turganda saytga birinchi kirgan
   odam admin bo'lib oladi.

Sozlamalar (muhit o'zgaruvchilari): `PORT` (standart 8090), `HOST` (standart 0.0.0.0), `DATA_DIR` (baza papkasi).

## Qarz muddati qanday hisoblanadi

- **SalesDoc** — har bir buyurtma bo'yicha: yuk chiqqan kundan manba sozlamasidagi kun (standart 15) o'tsa —
  muddati o'tgan.
- **Linko** — mijoz balansi bo'yicha (buyurtmalarga bo'linmagan). Tizim qarz qachon oshib, qachon kamayganini o'zi
  kuzatadi: to'lov eng eski qarzni yopadi (FIFO). Eng eski to'lanmagan qarzdan sozlamadagi kun (standart 30) o'tsa —
  muddati o'tgan. Linko'ning o'z to'lov muddati o'tgan bo'lsa, u ham hisobga olinadi. Qarz qachon paydo bo'lgani hali
  aniq bo'lmasa (mijoz yaqinda yuk olgan, eski qarzi ham bo'lishi mumkin) — sariq **"? aniq emas"** belgisi chiqadi.

## Tarix, qarz yoshi va to'lov intizomi

- **Qarz yoshi** — dashboard'da qarz guruhlarga bo'linadi: muddatida / 1–15 / 16–30 / 31–60 / 61–90 / 90+ kun
  o'tgan / muddati noma'lum. Guruhni bosish (yoki filtrdagi "Qarz yoshi") — shu guruh bo'yicha filtr.
- **Kunlik surat** — har yangilashda bugungi holat (har mijoz bo'yicha qarz va muddati o'tgan qismi) saqlanadi.
  "Qarz dinamikasi" grafigi shundan oxirgi 90 kunni ko'rsatadi (manba/agent filtri bilan). Grafik kamida 2 kunlik
  ma'lumot yig'ilgach chiqadi.
- **Yuk va to'lov hodisalari** — tizim har yangilashda qarz qayerda oshgani (yangi yuk) va kamaygani (to'lov)ni
  yozib boradi; to'lovda — qarz muddatidan necha kun o'tib yopilgani. Mijoz qatorini ochganda: so'nggi 90 kunda
  nasiyaga qancha olgani, qancha to'lagani, nechta qarz o'z vaqtida yopilgani. Bu keyingi bosqichdagi kredit limiti
  uchun asos.
- Surat va hodisalar 2 yil saqlanadi. Manba birinchi marta yuklanganda hodisa yozilmaydi (bor qarz "yangi yuk"
  bo'lib ketmasligi uchun) — tarix o'sha kundan boshlanadi.

## Kredit limiti

Har mijoz (va valyuta) uchun tizim limit taklif qiladi:

    limit = oylik nasiya xaridi × (to'lov muddati / 30) × intizom koeffitsienti

- **Oylik xarid** — tizim kuzatgan yuklardan (oxirgi 180 kun). Kuzatuv hali qisqa bo'lsa — hozirgi qarzdan
  (30 kundan ko'p kechikkan mijozda — faqat muddati o'tmagan qismidan).
- **Koeffitsient** (so'nggi 90 kunda yopilgan qarzlar bo'yicha): a'lo 1.5 (90%+ o'z vaqtida), yaxshi 1.3 (70%+),
  o'rta 1.0 (40%+), yomon 0.6. Hozir 30 kundan ko'p kechikkan — yomon; 90 kundan ko'p — **faqat naqd** (limit 0).
  Hozir 7 kundan ko'p kechikkan mijoz o'rtadan yuqori bo'lmaydi.
- **Yangi mijoz** (kuzatuv boshlangandan keyin paydo bo'lgan, 90 kungacha) — 5 mln so'm / $500 dan oshmaydi.
- Hamma raqamlar **Admin panel → Sozlamalar → Kredit limiti qoidalari**da o'zgartiriladi.

Dashboard'da: "Limitdan oshgan" kartochkasi, filtr (oshganlar / faqat naqd / limitga yaqin), jadvalda "Limit" ustuni
(necha foizi ishlatilgan). Mijoz qatorini ochganda — limit, qancha yana nasiyaga berish mumkin va limit qanday
hisoblangani. **Admin** shu yerda limitni qo'lda qo'yishi (bo'sh — tizim taklifi, 0 — faqat naqd) va mijozga alohida
to'lov muddatini berishi mumkin. Alohida muddat muddati o'tganini hisoblashga ham ta'sir qiladi. Har o'zgarish kim va
qachon qilgani bilan jurnalga yoziladi.

Limit hozircha **ko'rsatadi va ogohlantiradi** — SalesDoc / Linko'da savdoni o'zi to'xtatmaydi.

## Telegram bot

**Sozlash (bir marta, admin):**
1. Telegram'da **@BotFather** → `/newbot` → botga nom va username bering (username `bot` bilan tugaydi).
2. BotFather bergan tokenni **Admin panel → Sozlamalar → Telegram bot**ga qo'ying → «Ulash».
3. Har bir xodim saytda yuqoridagi **Telegram** tugmasini bosadi → «Telegram'da ochish» → START. Tamom.

**Bot nima qiladi:**
- **Darhol ogohlantiradi** (holat yomonlashganda, bitta voqea — bitta xabar):
  - qarz muddati o'tdi / 30 kundan / 90 kundan ko'p kechikdi — agentga (90+ — adminga ham);
  - mijoz limitdan oshdi yoki "faqat naqd" bo'ldi — agentga va adminga;
  - **taqiq buzildi**: nasiya berilmasligi kerak bo'lgan mijozga yangi yuk chiqdi — agentga va adminga;
  - admin mijozga limitni 0 qilsa — agent darhol biladi.
- **Har kuni ertalab hisobot** (soati sozlamada, standart 09:00): jami va muddati o'tgan qarz, eng ko'p
  kechikkanlar, bugun-ertaga to'lashi kerak bo'lganlar, stop-list soni; adminga — tasdiqlanmagan to'lovlar ham.
- **Buyruqlar:** `/qarz` — hisobot, `/stop` — nasiya berilmaydigan mijozlar, `/mijoz nom` (yoki shunchaki nom /
  telefon) — mijozning qarzi, limiti va "yana qancha nasiya berish mumkin", `/uzish` — botni uzish.
- Har kim faqat o'z mijozlarini ko'radi (saytdagi kabi). Guruh chatlarida bot javob bermaydi.

**Muhim:**
- Token — botning paroli: hech kimga yubormang. U faqat bazada saqlanadi, sahifada ko'rsatilmaydi.
- Bitta token bilan **bir vaqtda faqat bitta server** ishlashi mumkin. Lokal kompyuterda va Railway'da bir xil
  bot bilan birga ishga tushirsangiz, bot ishlamaydi — lokalda sinab bo'lgach, tokenni Railway'dagisiga qo'ying
  (yoki sinov uchun alohida bot oching).
- Bot tashqi manzil (webhook) talab qilmaydi — server Telegram'dan xabarlarni o'zi so'rab turadi.
- Birinchi ishga tushganda eski holatlar bo'yicha xabar yuborilmaydi — ogohlantirishlar shundan keyingi
  o'zgarishlar bo'yicha keladi.

## Himoyalar

- Sayt bo'sh yoki keskin kam ma'lumot qaytarsa (yozuvlar soni yoki jami qarz 2 barobardan ko'p kamaysa), eski
  ma'lumot o'chirilmaydi va kutilayotgan to'lovlar tasdiqlanmaydi. Admin qo'lda yangilab, natijani tasdiqlashi mumkin.
- Bitta akkauntga 10 daqiqada 10 tadan ortiq noto'g'ri parol bilan kirib bo'lmaydi.

## Tuzilishi

- `server.py` — server: saytlardan ma'lumot olish, baza (SQLite), API, Telegram bot. Faqat Python standart kutubxonasi
  (Excel import uchun `openpyxl`).
- `web/index.html` — butun sahifa (HTML, CSS, JavaScript bitta faylda).
