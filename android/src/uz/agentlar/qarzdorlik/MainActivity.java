package uz.agentlar.qarzdorlik;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.res.Configuration;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.view.Window;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import java.io.OutputStream;
import java.nio.charset.StandardCharsets;

/**
 * Agentlar qarzdorligi — saytni (R.string.app_url) ilova oynasida ochadi. Sahifadagi hamma yangilik saytdan
 * keladi: ilovani qayta o'rnatish faqat shu kod o'zgarganda kerak bo'ladi.
 *
 * Sahifa bilan "AQApp" obyekti orqali gaplashadi: mavzu (status bar rangi), faylni saqlash (CSV),
 * ilova versiyasi (yangilash xabari uchun), internet yo'q sahifasidan qayta urinish.
 */
public class MainActivity extends Activity {
    private static final int REQ_FILE = 1, REQ_SAVE = 2;
    private static final String OFFLINE = "file:///android_asset/offline.html";

    private WebView web;
    private String home, host;
    private ValueCallback<Uri[]> fileCallback;
    private String saveContent;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        home = getString(R.string.app_url);
        host = Uri.parse(home).getHost();

        web = new WebView(this);
        setContentView(web);
        boolean night = (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK)
                == Configuration.UI_MODE_NIGHT_YES;
        applyTheme(night);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);        // ilovaning o'z fayli (offline.html) bundan qat'i nazar ochiladi
        s.setAllowContentAccess(false);
        s.setUserAgentString(s.getUserAgentString() + " AQApp/" + appVersionName());
        CookieManager.getInstance().setAcceptCookie(true);

        web.addJavascriptInterface(new Bridge(), "AQApp");
        web.setWebViewClient(new Client());
        web.setWebChromeClient(new Chrome());
        // yuklab olinadigan fayllar (masalan, ilovaning yangi versiyasi) — telefon brauzerida
        web.setDownloadListener((url, ua, disposition, mime, length) -> openExternal(Uri.parse(url)));

        if (state == null || web.restoreState(state) == null) {
            web.loadUrl(home);
        }
    }

    /** Status bar va pastki panel ranglari sahifa mavzusiga mos (kunduzgi / tungi). */
    private void applyTheme(boolean dark) {
        int bar = dark ? 0xFF14151B : 0xFFFFFFFF;
        int bg = dark ? 0xFF1D1E26 : 0xFFF3F4F8;
        Window w = getWindow();
        w.setStatusBarColor(bar);
        w.setNavigationBarColor(bg);
        web.setBackgroundColor(bg);
        View d = w.getDecorView();
        int f = d.getSystemUiVisibility();
        f = dark ? f & ~View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR : f | View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR;
        if (Build.VERSION.SDK_INT >= 26) {
            f = dark ? f & ~View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR : f | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        }
        d.setSystemUiVisibility(f);
    }

    private void openExternal(Uri u) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, u).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        } catch (ActivityNotFoundException e) {
            toast("Buni ochadigan ilova topilmadi");
        }
    }

    private void toast(String t) {
        Toast.makeText(this, t, Toast.LENGTH_SHORT).show();
    }

    @SuppressWarnings("deprecation")
    private int appVersionCode() {
        try {
            return getPackageManager().getPackageInfo(getPackageName(), 0).versionCode;
        } catch (Exception e) {
            return 0;
        }
    }

    private String appVersionName() {
        try {
            return getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
        } catch (Exception e) {
            return "";
        }
    }

    /** Sahifa chaqiradigan funksiyalar (window.AQApp). */
    private class Bridge {
        @JavascriptInterface
        public int versionCode() {
            return appVersionCode();
        }

        @JavascriptInterface
        public String versionName() {
            return appVersionName();
        }

        @JavascriptInterface
        public void setTheme(String t) {
            runOnUiThread(() -> applyTheme("dark".equals(t)));
        }

        /** Faylni telefonga saqlash: foydalanuvchi joy va nomni tanlaydi (ruxsat so'ralmaydi). */
        @JavascriptInterface
        public void saveFile(String name, String mime, String content) {
            runOnUiThread(() -> {
                saveContent = content;
                Intent i = new Intent(Intent.ACTION_CREATE_DOCUMENT);
                i.addCategory(Intent.CATEGORY_OPENABLE);
                i.setType(mime == null || mime.isEmpty() ? "application/octet-stream" : mime);
                i.putExtra(Intent.EXTRA_TITLE, name);
                try {
                    startActivityForResult(i, REQ_SAVE);
                } catch (ActivityNotFoundException e) {
                    saveContent = null;
                    toast("Faylni saqlab bo'lmadi");
                }
            });
        }

        @JavascriptInterface
        public void retry() {
            runOnUiThread(() -> web.loadUrl(home));
        }
    }

    private class Client extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
            Uri u = r.getUrl();
            // faqat o'z saytimiz ilova ichida; telefon (tel:), Telegram va boshqa saytlar — tashqi ilovada
            if ("https".equals(u.getScheme()) && host != null && host.equalsIgnoreCase(u.getHost())) {
                return false;
            }
            openExternal(u);
            return true;
        }

        @Override
        public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
            if (r.isForMainFrame()) {
                v.loadUrl(OFFLINE);
            }
        }

        @Override
        public void onPageFinished(WebView v, String url) {
            CookieManager.getInstance().flush();   // kirish (sessiya) ilova yopilsa ham saqlanib qolsin
        }
    }

    private class Chrome extends WebChromeClient {
        /** Fayl tanlash (Admin panel → Linko Excel importi). */
        @Override
        public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
            if (fileCallback != null) {
                fileCallback.onReceiveValue(null);
            }
            fileCallback = cb;
            Intent i = new Intent(Intent.ACTION_GET_CONTENT);
            i.addCategory(Intent.CATEGORY_OPENABLE);
            i.setType("*/*");
            try {
                startActivityForResult(Intent.createChooser(i, "Faylni tanlang"), REQ_FILE);
            } catch (ActivityNotFoundException e) {
                fileCallback = null;
                return false;
            }
            return true;
        }
    }

    @Override
    protected void onActivityResult(int req, int res, Intent data) {
        if (req == REQ_FILE) {
            if (fileCallback != null) {
                fileCallback.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(res, data));
                fileCallback = null;
            }
            return;
        }
        if (req == REQ_SAVE) {
            String c = saveContent;
            saveContent = null;
            if (res != RESULT_OK || data == null || data.getData() == null || c == null) {
                return;
            }
            try (OutputStream o = getContentResolver().openOutputStream(data.getData())) {
                o.write(c.getBytes(StandardCharsets.UTF_8));
                toast("Fayl saqlandi");
            } catch (Exception e) {
                toast("Faylni saqlab bo'lmadi");
            }
            return;
        }
        super.onActivityResult(req, res, data);
    }

    /** "Orqaga": avval sahifadagi ochiq oyna yopiladi, keyin admin paneldan dashboard'ga, keyin ilova fonga ketadi. */
    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        String u = web.getUrl();
        if (u == null || u.startsWith("file:")) {
            finish();
            return;
        }
        web.evaluateJavascript("(window.aqBack && window.aqBack()) ? 1 : 0", v -> {
            if ("1".equals(v)) {
                return;
            }
            if (web.canGoBack()) {
                web.goBack();
            } else {
                moveTaskToBack(true);
            }
        });
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
        web.evaluateJavascript("window.aqResume && window.aqResume()", null);   // qaytganda ma'lumot yangilanadi
    }

    @Override
    protected void onPause() {
        web.onPause();
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    protected void onDestroy() {
        web.destroy();
        super.onDestroy();
    }
}
