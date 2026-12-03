package bench;

import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.time.Duration;
import java.util.HexFormat;
import java.util.Map;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

@SpringBootApplication
@RestController
public class BenchmarkApplication {
    private final HttpClient upstream;
    private final HttpRequest delay;
    private final int iterations;

    public BenchmarkApplication(@Value("${UPSTREAM_URL}") URI upstreamUrl,
                                @Value("${DEFAULT_TIMEOUT_MS}") long timeoutMs,
                                @Value("${CPU_ITERATIONS}") int iterations) {
        this.upstream = HttpClient.newBuilder()
                .version(HttpClient.Version.HTTP_1_1)
                .connectTimeout(Duration.ofMillis(timeoutMs))
                .build();
        this.delay = HttpRequest.newBuilder(upstreamUrl)
                .timeout(Duration.ofMillis(timeoutMs))
                .GET()
                .build();
        this.iterations = iterations;
    }

    public static void main(String[] args) {
        SpringApplication.run(BenchmarkApplication.class, args);
    }

    @GetMapping("/health")
    public Map<String, Object> health() {
        return Map.of("virtual", Thread.currentThread().isVirtual());
    }

    @GetMapping("/io")
    public Map<String, String> io() {
        try {
            var response = upstream.send(delay, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8));
            if (response.statusCode() != 200 || !response.body().equals("OK")) {
                throw new ResponseStatusException(HttpStatus.BAD_GATEWAY);
            }
            return Map.of("scenario", "io", "payload", "OK");
        } catch (IOException e) {
            throw new ResponseStatusException(HttpStatus.BAD_GATEWAY, "Upstream I/O failure", e);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Request interrupted", e);
        }
    }

    @GetMapping("/cpu")
    public Map<String, Object> cpu() throws NoSuchAlgorithmException {
        var sha256 = MessageDigest.getInstance("SHA-256");
        byte[] state = new byte[32];
        for (int i = 0; i < iterations; i++) {
            state = sha256.digest(state);
        }
        return Map.of("scenario", "cpu", "digest", HexFormat.of().formatHex(state), "iterations", iterations);
    }
}
