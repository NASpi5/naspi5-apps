package com.naspi5.kit;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.Context;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.text.InputType;
import android.text.TextUtils;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowInsetsController;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.Toast;

/**
 * A thin shell around your self-hosted Kit page. It stores only the page's address; what's in your
 * bags lives on your server (and, for offline use, in the page's own storage). Other links open in other apps.
 */
public class MainActivity extends Activity {
    static final String ACTION_SETUP = "com.naspi5.kit.SETUP";
    private static final String PREFS = "kit";
    private static final String KEY_URL = "server_url";

    /** Tells the app when the page switches between Day and Night, so the system bars follow. */
    private static final String WATCH_THEME = "(function(){if(window.__kitApp)return;window.__kitApp=1;"
            + "var r=document.documentElement,s=function(){KitApp.setTheme(r.classList.contains('dark')?'dark':'light')};"
            + "new MutationObserver(s).observe(r,{attributes:true,attributeFilter:['class']});s();})()";

    private WebView web;
    private String lastUrl;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        web = new WebView(this);
        setContentView(web);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setUserAgentString(s.getUserAgentString() + " KitApp/" + BuildInfo.VERSION);

        web.addJavascriptInterface(new Bridge(), "KitApp");
        web.setWebViewClient(new Client());
        applyBars(isNight());

        if (state != null && web.restoreState(state) != null) {
            return;
        }
        route(getIntent(), true);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        route(intent, false);
    }

    /** Launcher taps keep the current page; kit:// links and the shortcut navigate. */
    private void route(Intent intent, boolean firstStart) {
        String base = serverUrl();
        String action = intent != null ? intent.getAction() : null;
        if (ACTION_SETUP.equals(action) || base.isEmpty()) {
            if (!base.isEmpty() && firstStart) {
                load(base + "/");
            }
            askServer(base);
            return;
        }
        Uri data = intent != null ? intent.getData() : null;
        if (data != null) {
            if ("kit".equals(data.getScheme())) {
                String frag = data.getEncodedFragment();
                load(base + "/" + (frag != null ? "#" + frag : ""));
                return;
            }
            if (isOurs(data)) {
                load(data.toString());
                return;
            }
        }
        if (firstStart) {
            load(base + "/");
        }
    }

    private void load(String url) {
        lastUrl = url;
        web.loadUrl(url);
    }

    private SharedPreferences prefs() {
        return getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    private String serverUrl() {
        String u = prefs().getString(KEY_URL, "");
        return u == null ? "" : u;
    }

    /** "myserver.tailnet.ts.net:10020" -> "https://myserver.tailnet.ts.net:10020"; null if unusable. */
    static String normalize(String raw) {
        String u = raw == null ? "" : raw.trim();
        if (u.isEmpty()) {
            return null;
        }
        if (!u.contains("://")) {
            u = "https://" + u;
        }
        Uri p = Uri.parse(u);
        String host = p.getHost();
        if (!"https".equalsIgnoreCase(p.getScheme()) || host == null || host.isEmpty()) {
            return null;
        }
        String path = p.getEncodedPath() == null ? "" : p.getEncodedPath();
        while (path.endsWith("/")) {
            path = path.substring(0, path.length() - 1);
        }
        return "https://" + p.getEncodedAuthority() + path;
    }

    private boolean isOurs(Uri u) {
        Uri base = Uri.parse(serverUrl());
        if (u == null || base.getHost() == null || u.getHost() == null) {
            return false;
        }
        return "https".equalsIgnoreCase(u.getScheme())
                && base.getHost().equalsIgnoreCase(u.getHost())
                && port(base) == port(u);
    }

    private static int port(Uri u) {
        return u.getPort() != -1 ? u.getPort() : 443;
    }

    private void askServer(final String current) {
        final EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setSingleLine(true);
        input.setHint("https://myserver.my-tailnet.ts.net:10020");
        input.setText(current);
        FrameLayout box = new FrameLayout(this);
        int pad = Math.round(20 * getResources().getDisplayMetrics().density);
        box.setPadding(pad, pad / 2, pad, 0);
        box.addView(input, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        AlertDialog.Builder b = new AlertDialog.Builder(this)
                .setTitle(R.string.server_title)
                .setMessage(R.string.server_message)
                .setView(box)
                .setCancelable(!current.isEmpty())
                .setPositiveButton(R.string.connect, new DialogInterface.OnClickListener() {
                    @Override
                    public void onClick(DialogInterface dialog, int which) {
                        String u = normalize(input.getText().toString());
                        if (u == null) {
                            Toast.makeText(MainActivity.this, R.string.server_invalid, Toast.LENGTH_LONG).show();
                            askServer(current);
                            return;
                        }
                        prefs().edit().putString(KEY_URL, u).apply();
                        web.clearHistory();
                        load(u + "/");
                    }
                });
        if (!current.isEmpty()) {
            b.setNegativeButton(android.R.string.cancel, null);
        }
        b.show();
    }

    private void openExternal(Uri u) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, u));
        } catch (ActivityNotFoundException e) {
            Toast.makeText(this, R.string.no_app, Toast.LENGTH_SHORT).show();
        }
    }

    /** Only shown before Kit's own offline copy exists: after the first visit the page opens offline by itself. */
    private void showOffline(String why) {
        boolean dark = isNight();
        String bg = dark ? "#121316" : "#edf1f9";
        String fg = dark ? "#e3e3e6" : "#1b1b21";
        String btn = dark ? "#c6ccd8" : "#4355b9";
        String btnFg = dark ? "#1b1d22" : "#ffffff";
        String html = "<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
                + "<style>body{margin:0;font:16px system-ui,sans-serif;background:" + bg + ";color:" + fg
                + ";display:flex;min-height:100vh;align-items:center;justify-content:center;text-align:center}"
                + "main{padding:24px;max-width:340px}h1{font-size:20px}p{opacity:.75}"
                + "button{border:0;border-radius:999px;padding:12px 22px;margin:6px;font:600 15px system-ui;background:"
                + btn + ";color:" + btnFg + "}button.alt{background:transparent;color:" + btn + "}</style></head>"
                + "<body><main><h1>Can't reach Kit</h1>"
                + "<p>Is Tailscale connected, and is the address right?</p>"
                + "<p style='font-size:12px'>" + TextUtils.htmlEncode(why == null ? "" : why) + "</p>"
                + "<button onclick='KitApp.retry()'>Try again</button><br>"
                + "<button class='alt' onclick='KitApp.changeServer()'>Change address</button>"
                + "</main></body></html>";
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
    }

    private boolean isNight() {
        int mode = getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK;
        return mode == Configuration.UI_MODE_NIGHT_YES;
    }

    /** Match the status and navigation bars to the page's Day/Night colours. */
    private void applyBars(boolean dark) {
        int bg = dark ? Color.rgb(0x12, 0x13, 0x16) : Color.rgb(0xED, 0xF1, 0xF9);
        Window w = getWindow();
        w.setStatusBarColor(bg);
        w.setNavigationBarColor(bg);
        WindowInsetsController c = w.getInsetsController();
        if (c != null) {
            int light = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                    | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
            c.setSystemBarsAppearance(dark ? 0 : light, light);
        }
        web.setBackgroundColor(bg);
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
    }

    @Override
    protected void onPause() {
        web.onPause();
        super.onPause();
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    protected void onDestroy() {
        web.stopLoading();
        web.destroy();
        super.onDestroy();
    }

    private final class Client extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri u = request.getUrl();
            if (isOurs(u)) {
                return false;
            }
            openExternal(u);
            return true;
        }

        @Override
        public void onPageStarted(WebView view, String url, Bitmap favicon) {
            if (url != null && isOurs(Uri.parse(url))) {
                lastUrl = url;
            }
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            if (url != null && isOurs(Uri.parse(url))) {
                view.evaluateJavascript(WATCH_THEME, null);
            }
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            if (request.isForMainFrame()) {
                showOffline(String.valueOf(error.getDescription()));
            }
        }
    }

    /** Called from the page (window.KitApp). */
    public final class Bridge {
        @JavascriptInterface
        public void setTheme(final String theme) {
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    applyBars("dark".equals(theme));
                }
            });
        }

        @JavascriptInterface
        public void changeServer() {
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    askServer(serverUrl());
                }
            });
        }

        @JavascriptInterface
        public void retry() {
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    String base = serverUrl();
                    if (base.isEmpty()) {
                        askServer("");
                    } else {
                        load(lastUrl != null ? lastUrl : base + "/");
                    }
                }
            });
        }
    }
}
