import java.nio.charset.StandardCharsets;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;

class Ci51930377245 {
    public static void main(String[] args) throws Exception {
        System.out.println(System.getProperty("os.name") + " / Java " + Runtime.version());
        probe(false);
        probe(true);
        probe(false);
    }

    static void probe(boolean deferRead) throws Exception {
        var start = System.nanoTime();
        var p = new ProcessBuilder(System.getenv("GODOT_BIN"), "--version").redirectErrorStream(true).start();
        try {
            var pipe = p.getInputStream();
            var exitedBeforeRead = deferRead && p.waitFor(10, TimeUnit.SECONDS);
            var readAt = System.nanoTime();
            if (deferRead) {
                System.out.printf("wait-first: elapsed=%dms exited=%s pending=%d bytes%n",
                        (readAt - start) / 1_000_000, exitedBeforeRead, pipe.available());
            }
            var reader = new FutureTask<>(pipe::readAllBytes);
            Thread.startVirtualThread(reader);
            if (!p.waitFor(10, TimeUnit.SECONDS)) {
                throw new AssertionError("did not exit with a reader");
            }
            var exitAt = System.nanoTime();
            var output = new String(reader.get(5, TimeUnit.SECONDS), StandardCharsets.UTF_8).strip();
            System.out.printf("%s: exit=%d total=%dms after_reader=%dms version=%s%n",
                    deferRead ? "delayed" : "concurrent", p.exitValue(), (exitAt - start) / 1_000_000,
                    (exitAt - readAt) / 1_000_000, output);
            if (!output.startsWith("4.5.") || p.exitValue() != 0 || exitedBeforeRead) {
                throw new AssertionError("unexpected control result");
            }
        } finally {
            p.destroyForcibly();
        }
    }
}
