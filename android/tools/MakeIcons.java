import javax.imageio.ImageIO;
import java.awt.Color;
import java.awt.Graphics2D;
import java.awt.Rectangle;
import java.awt.RenderingHints;
import java.awt.TexturePaint;
import java.awt.geom.RoundRectangle2D;
import java.awt.image.BufferedImage;
import java.io.File;

/**
 * Ilova ikonkalarini logotipdan (android/tools/logo-source.jpeg) yasaydi: sayt uchun (web/icons) va
 * Android uchun (android/res/mipmap-*, drawable-*). Faqat JDK kerak:
 *
 *     java android/tools/MakeIcons.java
 *
 * Logotip rasmdagi fon rangidan farq qiladigan piksellar bo'yicha avtomatik topiladi, fon rangi burchaklardan olinadi.
 */
public class MakeIcons {
    static BufferedImage pad;     // atrofi fon bilan kengaytirilgan manba (kesishda chetdan chiqib ketmaslik uchun)
    static Color bg;
    static double cx, cy, side;   // logotip markazi va o'lchami (pad koordinatasida)

    public static void main(String[] a) throws Exception {
        String root = a.length > 0 ? a[0] : ".";
        BufferedImage src = ImageIO.read(new File(root, "android/tools/logo-source.jpeg"));
        int W = src.getWidth(), H = src.getHeight();
        long r = 0, g = 0, b = 0, n = 0;
        for (int[] c : new int[][]{{0, 0}, {W - 24, 0}, {0, H - 24}, {W - 24, H - 24}})
            for (int y = c[1]; y < c[1] + 24; y++)
                for (int x = c[0]; x < c[0] + 24; x++) {
                    int p = src.getRGB(x, y);
                    r += p >> 16 & 255; g += p >> 8 & 255; b += p & 255; n++;
                }
        bg = new Color((int) (r / n), (int) (g / n), (int) (b / n));
        int x0 = W, y0 = H, x1 = 0, y1 = 0;
        for (int y = 0; y < H; y++)
            for (int x = 0; x < W; x++) {
                int p = src.getRGB(x, y);
                int d = Math.max(Math.abs((p >> 16 & 255) - bg.getRed()), Math.max(Math.abs((p >> 8 & 255) - bg.getGreen()),
                        Math.abs((p & 255) - bg.getBlue())));
                if (d > 60) { x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y); }
            }
        int P = Math.max(W, H) * 2;
        pad = new BufferedImage(W + 2 * P, H + 2 * P, BufferedImage.TYPE_INT_RGB);
        Graphics2D pg = pad.createGraphics();
        pg.setColor(bg); pg.fillRect(0, 0, pad.getWidth(), pad.getHeight());
        pg.drawImage(src, P, P, null); pg.dispose();
        // fonga juda yaqin piksellar (JPEG shovqini) — aynan fon rangi: tekis fon, PNG fayllar kichik
        for (int y = P; y < P + H; y++)
            for (int x = P; x < P + W; x++) {
                int p = pad.getRGB(x, y);
                int d = Math.max(Math.abs((p >> 16 & 255) - bg.getRed()), Math.max(Math.abs((p >> 8 & 255) - bg.getGreen()),
                        Math.abs((p & 255) - bg.getBlue())));
                if (d <= 10) pad.setRGB(x, y, bg.getRGB());
            }
        cx = P + (x0 + x1) / 2.0; cy = P + (y0 + y1) / 2.0; side = Math.max(x1 - x0, y1 - y0);
        System.out.printf("fon #%02x%02x%02x, logotip %dx%d (%d,%d)%n", bg.getRed(), bg.getGreen(), bg.getBlue(),
                x1 - x0, y1 - y0, x0, y0);

        File web = new File(root, "web/icons");
        // sayt va o'rnatiladigan sayt-ilova (PWA)
        save(rounded(192, 0, .22, .62), web, "icon-192.png");
        save(rounded(512, 0, .22, .62), web, "icon-512.png");
        save(square(512, .50), web, "maskable-512.png");
        save(square(180, .62), web, "apple-touch-icon.png");
        save(rounded(32, 0, .24, .80), web, "favicon-32.png");
        save(rounded(96, 0, .26, .78), web, "logo-96.png");   // sahifadagi logotip (menyu, kirish oynasi)

        File res = new File(root, "android/res");
        String[] dpi = {"mdpi", "hdpi", "xhdpi", "xxhdpi", "xxxhdpi"};
        int[] px = {48, 72, 96, 144, 192};
        for (int i = 0; i < dpi.length; i++) {
            // Android 8 dan eski: oddiy ikonka
            save(rounded(px[i], .04, .2, .62), new File(res, "mipmap-" + dpi[i]), "ic_launcher.png");
            // Android 8+: moslashuvchan ikonka oldi qismi (108dp, logotip markaziy 66dp doira ichida)
            save(square(px[i] * 108 / 48, .44), new File(res, "drawable-" + dpi[i]), "ic_launcher_fg.png");
        }
        System.out.println("ikonkalar tayyor");
    }

    /** Butun maydon fon rangida, logotip markazda, kengligi o'lchamning `frac` ulushi. */
    static BufferedImage square(int size, double frac) {
        double s = side / frac;   // manbadan kesiladigan kvadrat
        int sx = (int) Math.round(cx - s / 2), sy = (int) Math.round(cy - s / 2), ss = (int) Math.round(s);
        BufferedImage cur = pad.getSubimage(sx, sy, ss, ss);
        int w = ss;
        while (w / 2 >= size * 2) {   // bosqichma-bosqich kichraytirish — keskin va toza chiqadi
            w /= 2;
            cur = scale(cur, w);
        }
        return scale(cur, size);
    }

    static BufferedImage scale(BufferedImage in, int size) {
        BufferedImage out = new BufferedImage(size, size, BufferedImage.TYPE_INT_ARGB);
        Graphics2D g = out.createGraphics();
        g.setRenderingHint(RenderingHints.KEY_INTERPOLATION, RenderingHints.VALUE_INTERPOLATION_BICUBIC);
        g.setRenderingHint(RenderingHints.KEY_RENDERING, RenderingHints.VALUE_RENDER_QUALITY);
        g.drawImage(in, 0, 0, size, size, null);
        g.dispose();
        return out;
    }

    /** Yumaloq burchakli (silliq chetli) ikonka; pad — chetdan bo'sh joy, rad — burchak radiusi (ulushlarda). */
    static BufferedImage rounded(int size, double pad, double rad, double frac) {
        int inner = (int) Math.round(size * (1 - 2 * pad));
        BufferedImage sq = square(inner, frac);
        BufferedImage out = new BufferedImage(size, size, BufferedImage.TYPE_INT_ARGB);
        Graphics2D g = out.createGraphics();
        g.setRenderingHint(RenderingHints.KEY_ANTIALIASING, RenderingHints.VALUE_ANTIALIAS_ON);
        double o = (size - inner) / 2.0, rr = inner * rad * 2;
        g.setPaint(new TexturePaint(sq, new Rectangle((int) Math.round(o), (int) Math.round(o), inner, inner)));
        g.fill(new RoundRectangle2D.Double(o, o, inner, inner, rr, rr));
        g.dispose();
        return out;
    }

    static void save(BufferedImage img, File dir, String name) throws Exception {
        dir.mkdirs();
        ImageIO.write(img, "png", new File(dir, name));
    }
}
