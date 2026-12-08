# Agentlar qarzdorligi — dashboard

Agentlarning mijozlari bo'yicha qarzdorlikni bitta joyda ko'rsatadi. Har bir agent o'z akkaunti bilan kiradi va
**faqat o'z mijozlarini** ko'radi; admin hammasini ko'radi va admin paneldan boshqaradi.

## Manbalar (faqat o'qish)

| Manba | Qayerdan | Nima olinadi |
|---|---|---|
| Rafiq (SalesDoc) | `rafiq.salesdoc.io` → Клиенты → Долги по заказам | `/clients/computation/AjaxIndex` (JSON): har bir qarzdor buyurtma |
| Garnier (SalesDoc) | `rafiqgarnier.salesdoc.io` → shu sahifa | xuddi shu |
| Linko | `app.linko.uz` | API: `https://<server>.linko.uz/ru/api/v1/stats/client_balances_expanded_by_responsible_agent/` **yoki** Excel import |

Saytlardagi ma'lumot o'zgartirilmaydi — dastur faqat o'qiydi.

> Linko API ulagichi **sinov rejimida**: javob formati hali haqiqiy akkaunt bilan tekshirilmagan.
> Ishlamasa, Linko'dan mijozlar balansini Excel'ga eksport qilib, Admin panel → Manbalar → Linko → "Excel yuklash" orqali yuklang.
> Linko akkauntida SMS tasdiqlash (2FA) yoqilgan bo'lsa, avtomatik kirib bo'lmaydi — 2FA'siz, faqat ko'rish huquqli foydalanuvchi oching.

## Ishga tushirish (Windows)

1. `ishga_tushirish.bat` ni ikki marta bosing (Python 3.10+ kerak).
2. Brauzerda `http://localhost:8090` ochiladi.
3. **Birinchi marta**: bosh admin akkauntini yaratasiz (F.I.Sh, login, parol).
4. Admin panel → **Manbalar**: har bir sayt uchun login/parolni kiriting → "Saqlash" → "Hozir yangilash".
5. Admin panel → **Akkauntlar** → "+ Akkaunt qo'shish":
   - rol **Agent** — pastdagi ro'yxatdan saytlardagi agent nomlarini belgilang
     (masalan *Tolipov Umidjon* uchun Linko'dagi "Umid Tolipov" va SalesDoc'dagi nomi).
     "Moslarini belgilash" tugmasi ism-familiya bo'yicha mos nomlarni o'zi topadi.
   - rol **Admin** — hamma ma'lumotni ko'radi va admin panelga kira oladi.
6. Admin panel → **Agent nomlari**: qaysi nom kimga biriktirilganini ko'rish va tez biriktirish.

Ma'lumotlar avtomatik har 15 daqiqada yangilanadi (Admin panel → Sozlamalar'da o'zgartiriladi).

## Agentlar telefondan kirishi uchun

Server `0.0.0.0:8090` da ishlaydi — bir xil Wi‑Fi tarmoqdagi telefonlardan `http://<kompyuter-IP>:8090` orqali kiriladi.
Internet orqali kirish uchun serverga (masalan Railway) joylang: `Dockerfile` tayyor, doimiy disk `/data` ga ulanadi.

## Fayllar

- `server.py` — backend (Python standart kutubxonasi, SQLite). Portni `PORT`, baza papkasini `DATA_DIR` o'zgaruvchisi bilan o'zgartirish mumkin.
- `web/index.html` — kirish, dashboard va admin panel (bitta sahifa).
- `data/app.db` — baza: akkauntlar (parollar PBKDF2 xesh), manbalar logini, qarz ma'lumotlari. **Hech kimga bermang, gitga qo'shmang.**
- `requirements.txt` — `openpyxl` (faqat Excel import uchun).

## Xavfsizlik

- Agent faqat o'ziga biriktirilgan agent nomlari bo'yicha qatorlarni oladi — filtr serverda qo'llanadi.
- Saytlar parollari admin panelga qaytarib yuborilmaydi (faqat "saqlangan" deb ko'rinadi).
- 10 daqiqada 10 ta noto'g'ri urinishdan keyin login vaqtincha bloklanadi.
