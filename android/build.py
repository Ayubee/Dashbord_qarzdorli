"""Android ilovani (APK) yig'adi — Gradle'siz, faqat Android SDK build-tools va JDK bilan.

    python android/build.py

Natija: web/app/agentlar-qarzdorligi.apk va web/app/version.json (sayt shu fayllarni beradi: ilova ichida
"yangi versiya" xabari va Android brauzerda "ilovani yuklab olish" havolasi shulardan).

Yangi versiya chiqarish: android/version.json'da "code"ni 1 ga oshiring ("name" — ko'rinadigan raqam, "note" —
foydalanuvchiga qisqa izoh), skriptni ishga tushiring, keyin git commit + push.

IMZO KALITI: birinchi yig'ishda loyiha papkasidan TASHQARIDA yaratiladi (standart: <loyiha>/../agentlar-qarzdorligi-imzo/,
o'zgartirish: AQ_KEYSTORE muhit o'zgaruvchisi). Uni zaxiralab qo'ying: kalit yo'qolsa, telefonlardagi ilovani
yangilab bo'lmaydi (o'chirib, qayta o'rnatish kerak bo'ladi). Kalitni git'ga qo'shmang va hech kimga yubormang.

Kerak: JDK 11+ (java, javac, keytool PATH'da), Android SDK: build-tools va platforms (ANDROID_HOME yoki
%LOCALAPPDATA%/Android/Sdk).
"""
import glob
import json
import os
import secrets
import shutil
import subprocess
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BUILD = os.path.join(HERE, "build")
OUT_DIR = os.path.join(ROOT, "web", "app")
APK_NAME = "agentlar-qarzdorligi.apk"
MIN_SDK, TARGET_SDK = 24, 34
KEY_DIR = os.environ.get("AQ_KEYSTORE") or os.path.join(os.path.dirname(ROOT), "agentlar-qarzdorligi-imzo")
KEYSTORE = os.path.join(KEY_DIR, "imzo.jks")
PASSFILE = os.path.join(KEY_DIR, "parol.txt")
ALIAS = "qarzdorlik"


def sdk():
    for p in (os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"),
              os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk"),
              os.path.expanduser("~/Android/Sdk"), os.path.expanduser("~/Library/Android/sdk")):
        if p and os.path.isdir(os.path.join(p, "build-tools")):
            return p
    sys.exit("Android SDK topilmadi (ANDROID_HOME ni ko'rsating).")


def latest(d):
    ver = lambda p: [int(x) if x.isdigit() else 0 for x in os.path.basename(p).replace("android-", "").split(".")]
    items = sorted(glob.glob(os.path.join(d, "*")), key=ver)
    if not items:
        sys.exit(f"Topilmadi: {d}")
    return items[-1]


def tool(bt, name):
    for ext in ("", ".exe", ".bat"):
        p = os.path.join(bt, name + ext)
        if os.path.isfile(p):
            return p
    sys.exit(f"build-tools ichida {name} yo'q")


def run(*cmd):
    print(">", " ".join(os.path.basename(str(c)) if i == 0 else str(c) for i, c in enumerate(cmd))[:200])
    subprocess.run([str(c) for c in cmd], check=True)


def ensure_key():
    if os.path.isfile(KEYSTORE) and os.path.isfile(PASSFILE):
        return
    if os.path.exists(KEYSTORE):
        sys.exit(f"{KEYSTORE} bor, lekin {PASSFILE} yo'q — parolni shu faylga yozing.")
    os.makedirs(KEY_DIR, exist_ok=True)
    pw = secrets.token_urlsafe(24)
    with open(PASSFILE, "w", encoding="ascii") as f:
        f.write(pw)
    run("keytool", "-genkeypair", "-keystore", KEYSTORE, "-storetype", "PKCS12", "-alias", ALIAS,
        "-keyalg", "RSA", "-keysize", "3072", "-validity", "10000", "-storepass:file", PASSFILE,
        "-dname", "CN=Agentlar qarzdorligi, O=Agentlar qarzdorligi, C=UZ")
    print(f"\nYangi imzo kaliti yaratildi: {KEYSTORE}\nUni (parol.txt bilan birga) zaxiralab qo'ying!\n")


def main():
    with open(os.path.join(HERE, "version.json"), encoding="utf-8") as f:
        ver = json.load(f)
    S = sdk()
    bt = latest(os.path.join(S, "build-tools"))
    jar = os.path.join(latest(os.path.join(S, "platforms")), "android.jar")
    aapt2, d8, zipalign, apksigner = (tool(bt, n) for n in ("aapt2", "d8", "zipalign", "apksigner"))
    ensure_key()

    shutil.rmtree(BUILD, ignore_errors=True)
    for d in ("gen", "classes", "dex"):
        os.makedirs(os.path.join(BUILD, d))
    res_zip = os.path.join(BUILD, "res.zip")
    base = os.path.join(BUILD, "base.apk")
    run(aapt2, "compile", "--dir", os.path.join(HERE, "res"), "-o", res_zip)
    run(aapt2, "link", "-o", base, "-I", jar, "--manifest", os.path.join(HERE, "AndroidManifest.xml"),
        "-A", os.path.join(HERE, "assets"), "--java", os.path.join(BUILD, "gen"),
        "--min-sdk-version", MIN_SDK, "--target-sdk-version", TARGET_SDK,
        "--version-code", ver["code"], "--version-name", ver["name"], res_zip)

    srcs = glob.glob(os.path.join(HERE, "src", "**", "*.java"), recursive=True) + \
        glob.glob(os.path.join(BUILD, "gen", "**", "*.java"), recursive=True)
    run("javac", "--release", "11", "-nowarn", "-Xlint:-options", "-encoding", "UTF-8", "-classpath", jar,
        "-d", os.path.join(BUILD, "classes"), *srcs)
    classes = glob.glob(os.path.join(BUILD, "classes", "**", "*.class"), recursive=True)
    run(d8, "--release", "--min-api", MIN_SDK, "--lib", jar, "--output", os.path.join(BUILD, "dex"), *classes)

    unsigned = os.path.join(BUILD, "unsigned.apk")
    shutil.copy(base, unsigned)
    with zipfile.ZipFile(unsigned, "a", zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(BUILD, "dex", "classes.dex"), "classes.dex")
    aligned = os.path.join(BUILD, "aligned.apk")
    run(zipalign, "-f", "-p", "4", unsigned, aligned)

    os.makedirs(OUT_DIR, exist_ok=True)
    out = os.path.join(OUT_DIR, APK_NAME)
    # PKCS12: kalit paroli ombor paroli bilan bir xil (--key-pass berilmasa shu ishlatiladi)
    run(apksigner, "sign", "--ks", KEYSTORE, "--ks-key-alias", ALIAS, "--ks-pass", "file:" + PASSFILE,
        "--out", out, aligned)
    run(apksigner, "verify", out)
    for f in glob.glob(out + ".idsig"):
        os.remove(f)
    with open(os.path.join(OUT_DIR, "version.json"), "w", encoding="utf-8") as f:
        json.dump({"code": ver["code"], "name": ver["name"], "note": ver.get("note", ""),
                   "url": "/app/" + APK_NAME}, f, ensure_ascii=False, indent=2)
    print(f"\nTayyor: {out}  ({os.path.getsize(out) // 1024} KB, versiya {ver['name']} / {ver['code']})")


if __name__ == "__main__":
    main()
