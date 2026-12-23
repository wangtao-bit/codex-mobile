package local.codex.pocket;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.TreeMap;

/** Entries are display names and public addresses only. Cookies stay in WebView. */
final class ComputerBook {
    static final String PRIMARY = "https://139.155.147.154/";
    static final String PREFIX = "computer:";
    private static final String SUFFIX = ".139-155-147-154.sslip.io/";
    final LinkedHashMap<String, String> names = new LinkedHashMap<>();

    static String address(String number) {
        String id = number.replace(" ", "").replace("-", "");
        return id.matches("[0-9]{12}") ? "https://cm-" + id + SUFFIX : null;
    }
    static String number(String url) {
        if (!url.startsWith("https://cm-") || !url.endsWith(SUFFIX) || url.length()!=11+12+SUFFIX.length()) return "";
        String id = url.substring(11,23);
        return url.equals(address(id)) ? id : "";
    }
    static String shortLabel(String url) {
        String id = number(url);
        return id.isEmpty() ? (PRIMARY.equals(url) ? "原电脑" : "旧入口")
                : id.substring(0,4)+" "+id.substring(4,8)+" "+id.substring(8);
    }
    ComputerBook(Map<String, ?> saved) {
        names.put(PRIMARY, "主电脑");
        for (String key : new TreeMap<>(saved).keySet()) {
            if (!key.startsWith(PREFIX) || !(saved.get(key) instanceof String)) continue;
            String url = key.substring(PREFIX.length());
            String name = ((String)saved.get(key)).trim();
            if ((url.equals(PRIMARY) || !number(url).isEmpty()) && valid(name)) names.put(url, name);
        }
    }
    static boolean valid(String name) {
        return !name.isEmpty() && name.length()<=24 && !name.matches("(?s).*[\\p{Cc}\\p{Cf}].*");
    }
    String last(String saved) {return names.containsKey(saved) ? saved : PRIMARY;}
}
