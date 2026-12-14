package trading.market;

import java.util.Map;

public interface Executor {
    Map<String, Object> visit(String previousState, Map<String, Object> context);
}
