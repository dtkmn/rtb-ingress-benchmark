package demo.adtech;

import io.micrometer.core.instrument.DistributionSummary;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.LongTaskTimer;
import io.micrometer.core.instrument.Tags;
import io.micrometer.core.instrument.composite.CompositeMeterRegistry;
import io.micrometer.prometheusmetrics.PrometheusConfig;
import io.micrometer.prometheusmetrics.PrometheusMeterRegistry;
import io.vertx.core.http.HttpServerConfig;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;

import java.util.List;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertTrue;

class HttpConnectionMetricsTest {
    private static final String HTTP = "http.server.active.connections";
    private static final String TCP = "tcp.active.connections";
    private static final String HOST = "127.0.0.1";

    private final CompositeMeterRegistry registry = new CompositeMeterRegistry();
    private final PrometheusMeterRegistry prometheus = new PrometheusMeterRegistry(PrometheusConfig.DEFAULT);

    HttpConnectionMetricsTest() {
        registry.add(prometheus);
    }

    @AfterEach
    void closeRegistries() {
        registry.close();
        prometheus.close();
    }

    @Test
    void firstScrapeSeesLiveSocketsWithoutWaitingForAnHttpStartEvent() {
        configure(8080);
        // Reproduce the bind order with no asynchronous startup notification.
        Gauge.builder(HTTP, () -> 0).tag("server.port", "8080").register(registry);
        DistributionSummary.builder("http.server.bytes.read").tag("server.port", "8080").register(registry);
        DistributionSummary.builder("http.server.bytes.written").tag("server.port", "8080").register(registry);
        LongTaskTimer.builder("http.server.connections").tag("server.port", "8080").register(registry);
        Gauge.builder("http.server.active.requests", () -> 1).tag("server.port", "8080").register(registry);
        var transport = Tags.of("protocol", "http", "host", HOST, "port", "8080");
        Gauge.builder(TCP, () -> 3).tags(transport).register(registry);
        registry.summary("tcp.bytes.read", transport).record(18);
        registry.summary("tcp.bytes.written", transport).record(42);
        var duration = LongTaskTimer.builder("tcp.connections").tags(transport).register(registry);
        var connection = duration.start();

        String scrape = prometheus.scrape();
        var samples = scrape.lines()
                .filter(line -> line.startsWith("http_server_active_connections{")).toList();
        assertEquals(List.of("http_server_active_connections{server_port=\"8080\"} 3.0"), samples);
        assertTrue(scrape.contains("http_server_active_requests{"));
        assertFalse(scrape.contains("http_server_connections_seconds"));
        assertFalse(scrape.contains("http_server_bytes_read"));
        assertFalse(scrape.contains("http_server_bytes_written"));
        assertEquals(18, prometheus.get("tcp.bytes.read").tags(transport).summary().totalAmount());
        assertEquals(42, prometheus.get("tcp.bytes.written").tags(transport).summary().totalAmount());
        assertEquals(1, prometheus.get("tcp.connections").tags(transport).longTaskTimer().activeTasks());
        connection.stop();
        assertEquals(0, duration.activeTasks());
    }

    @Test
    void removesInactiveTransportMetersOnlyForTheMatchingListener() {
        configure(8080);
        Gauge.builder(HTTP, () -> 0).tags("server.port", "8080", "region", "local").register(registry);
        var otherPort = registry.summary("http.server.bytes.written", "server.port", "9090", "region", "local");
        var otherRegion = registry.summary("http.server.bytes.written", "server.port", "8080", "region", "other");
        var written = registry.summary("http.server.bytes.written", "server.port", "8080", "region", "local");
        Gauge.builder(TCP, () -> 1)
                .tags("protocol", "http", "host", HOST, "port", "9090").register(registry);
        assertEquals(3, registry.find("http.server.bytes.written").summaries().size());

        Gauge.builder(TCP, () -> 1)
                .tags("protocol", "http", "host", HOST, "port", "8080").register(registry);
        var remaining = registry.find("http.server.bytes.written").summaries();
        assertEquals(2, remaining.size());
        assertTrue(remaining.containsAll(List.of(otherPort, otherRegion)));
        assertFalse(remaining.contains(written));
    }

    @Test
    void tracksOpenSocketsForTheMatchingHttpListener() {
        configure(8080);
        var original = Gauge.builder(HTTP, () -> 0)
                .tags("server.port", "8080", "region", "test")
                .description("Open HTTP connections").register(registry);
        Gauge.builder(TCP, () -> 7)
                .tags("protocol", "http", "host", HOST, "port", "9000").register(registry);
        Gauge.builder(TCP, () -> 9)
                .tags("protocol", "tcp", "host", HOST, "port", "8080").register(registry);
        var connections = new AtomicInteger();
        var source = Gauge.builder(TCP, connections::get)
                .tags("protocol", "http", "host", HOST, "port", "8080").register(registry);

        assertEquals(1, prometheus.find(HTTP).gauges().size());
        Gauge http = prometheus.get(HTTP).tag("server.port", "8080").gauge();
        assertEquals(original.getId().getTags(), http.getId().getTags());
        assertEquals(original.getId().getDescription(), http.getId().getDescription());
        assertSame(source, registry.get(TCP).tags(source.getId().getTags()).gauge());
        for (int open : new int[]{0, 5, 1, 0}) {
            connections.set(open);
            assertEquals(open, http.value());
            assertEquals(open, source.value());
        }
    }

    @Test
    void randomPortKeepsTheHttpLabelAndUsesTheMatchingVertxPortId() {
        configure(-10);
        Gauge.builder(HTTP, () -> 0).tag("server.port", "UNSET").register(registry);
        Gauge.builder(TCP, () -> 3)
                .tags("protocol", "http", "host", HOST, "port", "-10").register(registry);

        assertEquals(3, prometheus.get(HTTP).tag("server.port", "UNSET").gauge().value());
    }

    @Test
    void leavesOriginalGaugeAloneWithoutAMatchingTransport() {
        configure(8080);
        var original = Gauge.builder(HTTP, () -> 2).tag("server.port", "8080").register(registry);
        Gauge.builder(TCP, () -> 9)
                .tags("protocol", "http", "host", "127.0.0.2", "port", "8080").register(registry);

        assertSame(original, registry.get(HTTP).gauge());
    }

    private void configure(int port) {
        var config = new HttpServerConfig().setTcpHost(HOST).setTcpPort(port);
        new HttpConnectionMetrics(registry).customizeHttpServer(config);
    }
}
