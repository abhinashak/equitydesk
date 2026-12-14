package core;

import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.List;

public class DbUtils {
    private static final String JDBC_URL = "jdbc:duckdb:";

    static {
        try {
            Class.forName("org.duckdb.DuckDBDriver");
        } catch (ClassNotFoundException e) {
            throw new ExceptionInInitializerError(e);
        }
    }

    public static Connection getConnection() throws SQLException {
        Connection conn = DriverManager.getConnection(JDBC_URL);
        Path baseDir = Path.of(".").toAbsolutePath().normalize();
        try {
            executeAllSql(conn, Path.of("sqls/all.sql"), baseDir);
        } catch (Exception ex) { throw new SQLException(ex); }
        return conn;
    }

    private static void executeAllSql(
            Connection conn, Path masterSqlFile, Path baseDir) throws Exception {

        if (!Files.exists(masterSqlFile)) {
            throw new IllegalArgumentException(
                    "Master SQL file not found: " + masterSqlFile.toAbsolutePath());
        }

        List<String> lines = Files.readAllLines(masterSqlFile);

        for (String rawLine : lines) {
            String line = rawLine.trim();

            if (line.isEmpty() || line.startsWith("--")) {
                continue;
            }

            if (line.regionMatches(true, 0, ".read ", 0, 6)) {
                String fileName = line.substring(6).trim();

                // Resolve paths from the project root, matching RunAllSQL.java.
                Path sqlPath = baseDir.resolve(fileName).normalize();

                if (!Files.exists(sqlPath)) {
                    throw new IllegalArgumentException(
                            "SQL file referenced by " + masterSqlFile
                                    + " was not found: " + sqlPath.toAbsolutePath());
                }

                //logger.info("Executing SQL file: {}", sqlPath);

                String sql = Files.readString(sqlPath);
                try (Statement stmt = conn.createStatement()) {
                    stmt.execute(sql);
                }

                //logger.info("Completed SQL file: {}", fileName);
            } else {
                throw new IllegalArgumentException(
                        "Unsupported line in " + masterSqlFile + ": " + line
                                + ". Expected a .read <file> entry or SQL comment.");
            }
        }
    }

}