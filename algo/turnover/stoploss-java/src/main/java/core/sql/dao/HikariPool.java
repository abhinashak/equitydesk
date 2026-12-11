/*
 *  Copyright 2022 Nurture.Farm
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

package core.sql.dao;

import com.zaxxer.hikari.HikariConfig;
import com.zaxxer.hikari.HikariDataSource;

import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.List;
import java.util.Properties;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

public class HikariPool implements IPool {

    private static final Logger LOG =
        LoggerFactory.getLogger(HikariPool.class);
    private String poolName;
    private HikariDataSource hikariDataSource;

    public HikariPool(String poolName) {
        this.poolName = poolName;
    }

    @Override
    public Connection getConnection() throws SQLException {
        if (hikariDataSource == null) {
            LOG.error("Hikari data source is not initialized for poolName : {}", poolName);
            throw new SQLException("Data source is not initialized");
        }
        Connection conn = hikariDataSource.getConnection();
        Path baseDir = Path.of(".").toAbsolutePath().normalize();
        try {
            executeAllSql(conn, Path.of("sqls/all.sql"), baseDir);
        } catch (Exception ex) { throw new SQLException(ex); }
        return conn;
    }

    /**
     * Executes every .read entry in sqls/all.sql, in file order.
     * All scripts use the same connection and therefore the same in-memory database.
     */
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


    @Override
    public void returnConnection(Connection returnedConnection) throws SQLException {}

    @Override
    public void start(DbConfig dbConfig) {
        HikariConfig config = new HikariConfig();
        config.setPoolName(dbConfig.getPoolName());
        config.setDriverClassName(dbConfig.getDriverClass());
        config.setJdbcUrl(dbConfig.getConnectionUrl());
        //config.setUsername(dbConfig.getLogin());
        //config.setPassword(dbConfig.getPassword());
        //config.setMaximumPoolSize(dbConfig.getMaxConnections());
        //config.setMinimumIdle(dbConfig.getIdleConnections());
        //config.setConnectionTestQuery(dbConfig.getTestSql());
        //config.setTransactionIsolation("TRANSACTION_READ_COMMITTED");
        //config.setConnectionTimeout(dbConfig.getConnectionTimeoutMillis());
        //config.setValidationTimeout(dbConfig.getValidationTimeoutMillis());
        //config.addDataSourceProperty("cachePrepStmts", "true");
        //config.addDataSourceProperty("prepStmtCacheSize", "250");
        //config.addDataSourceProperty("prepStmtCacheSqlLimit", "2048");
        config.setConnectionInitSql(dbConfig.getInitializeSql());
        this.hikariDataSource = new HikariDataSource(config);
    }

    @Override
    public void stop() {
        if (hikariDataSource != null) {
            hikariDataSource.close();
        }
    }

    @Override
    public void stop(boolean releaseConnection) {
        if (hikariDataSource != null) {
            hikariDataSource.close();
        }
    }
}
