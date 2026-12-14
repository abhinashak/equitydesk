package stoploss;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.*;

/**
 * Splits a .sql file into statements (quote- and comment-aware) and understands the DuckDB-CLI
 * ".read other.sql" dot-command, which JDBC does not know. Other dot-commands (.mode, .timer ...) are skipped.
 */
public final class SqlScript {
    private SqlScript() { }

    /** Returns the executable statements in order, with ".read" files expanded in place. */
    public static List<String> load(Path script) throws IOException {
        return load(script, 0);
    }

    private static List<String> load(Path script, int depth) throws IOException {
        if (depth > 10) throw new IOException("'.read' nesting too deep at " + script);
        List<String> out = new ArrayList<>();
        StringBuilder sqlChunk = new StringBuilder();
        for (String line : Files.readAllLines(script)) {
            String t = line.strip();
            if (t.matches("^\\.[A-Za-z]+.*")) {                  // CLI dot-command (not a number like .5)
                out.addAll(split(sqlChunk.toString()));            // finish the statements before it
                sqlChunk.setLength(0);
                String[] p = t.split("\\s+", 2);
                if (p[0].equals(".read") && p.length == 2) {
                    Path target = Path.of(p[1].replace("'", "").replace("\"", ""));
                    if (!Files.exists(target)) target = script.toAbsolutePath().getParent().resolve(target.getFileName());
                    out.addAll(load(target, depth + 1));
                } else {
                    System.out.println("[sql] ignoring CLI command: " + t);
                }
                continue;
            }
            sqlChunk.append(line).append('\n');
        }
        out.addAll(split(sqlChunk.toString()));
        return out;
    }

    /** Splits on ';' outside of '...' / "..." strings and comments (comments are dropped). */
    static List<String> split(String sql) {
        List<String> out = new ArrayList<>();
        StringBuilder cur = new StringBuilder();
        boolean sq = false, dq = false;
        int n = sql.length();
        for (int i = 0; i < n; i++) {
            char c = sql.charAt(i);
            if (!sq && !dq && c == '-' && i + 1 < n && sql.charAt(i + 1) == '-') {          // line comment
                while (i < n && sql.charAt(i) != '\n') i++;
                cur.append('\n');
                continue;
            }
            if (!sq && !dq && c == '/' && i + 1 < n && sql.charAt(i + 1) == '*') {          // block comment
                int end = sql.indexOf("*/", i + 2);
                i = end < 0 ? n : end + 1;
                cur.append(' ');
                continue;
            }
            if (c == '\'' && !dq) sq = !sq;
            else if (c == '"' && !sq) dq = !dq;
            if (c == ';' && !sq && !dq) {
                String s = cur.toString().strip();
                if (!s.isEmpty()) out.add(s);
                cur.setLength(0);
            } else {
                cur.append(c);
            }
        }
        String tail = cur.toString().strip();
        if (!tail.isEmpty()) out.add(tail);
        return out;
    }
}
