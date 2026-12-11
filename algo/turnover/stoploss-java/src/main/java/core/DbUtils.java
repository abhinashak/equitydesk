package core;

import core.sql.dao.DbConfig;
import core.sql.dao.PoolFactory;

import java.sql.Connection;
import java.sql.SQLException;

public class DbUtils {
    public static Connection getConnection() throws SQLException {
        final Connection con;
        DbConfig dbConfig = new DbConfig();
        dbConfig.setPoolName("duckdb");
        dbConfig.setDriverClass("org.duckdb.DuckDBDriver");
        dbConfig.setConnectionUrl("jdbc:duckdb:");
        PoolFactory.getInstance().setup(dbConfig);
        return PoolFactory.getDefaultPool().getConnection();
    }
}
