import java.io.IOException;
import java.io.InputStream;
import java.net.URISyntaxException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.jar.JarFile;

/**
 * Self-extracting loader for the compiler size-validation JAR only.
 *
 * The JNI entry point intentionally retains the existing Probe API. The
 * resources are content-addressed in the JAR, but materialized with their
 * original paths (needed for relative header includes and linker arguments).
 * This is not the final production GDCC compiler API.
 */
public final class GDCCDistribution {
    private static final String ROOT = "META-INF/gdcc/";
    private static final String RESOURCE_PREFIX = ROOT + "resources/";
    private static final List<String> TARGETS = List.of(
            "linux-x64", "linux-arm64", "windows-x64", "windows-arm64",
            "macos-x64", "macos-arm64");

    public static String hostId() {
        String os = System.getProperty("os.name").toLowerCase(Locale.ROOT);
        String arch = System.getProperty("os.arch").toLowerCase(Locale.ROOT);
        String osId = os.startsWith("windows") ? "windows"
                : os.startsWith("mac") || os.startsWith("darwin") ? "macos"
                : os.startsWith("linux") ? "linux" : "";
        String archId = switch (arch) {
            case "x86_64", "amd64" -> "x64";
            case "aarch64", "arm64" -> "arm64";
            default -> "";
        };
        String host = osId + "-" + archId;
        if (!TARGETS.contains(host)) throw new IllegalStateException("unsupported host: " + os + "/" + arch);
        return host;
    }

    private static String libraryName(String host) {
        if (host.startsWith("windows-")) return "gdcc_jni_probe.dll";
        if (host.startsWith("macos-")) return "libgdcc_jni_probe.dylib";
        return "libgdcc_jni_probe.so";
    }

    private static JarFile ownJar() throws IOException {
        try {
            return new JarFile(Path.of(GDCCDistribution.class.getProtectionDomain()
                    .getCodeSource().getLocation().toURI()).toFile(), true);
        } catch (URISyntaxException e) {
            throw new IOException("cannot locate distribution JAR", e);
        }
    }

    private static Path checkedPath(Path root, String relative) throws IOException {
        if (relative.isEmpty() || relative.startsWith("/") || relative.indexOf('\\') != -1
                || relative.indexOf(':') != -1)
            throw new IOException("invalid resource path: " + relative);
        for (String part : relative.split("/", -1))
            if (part.isEmpty() || part.equals(".") || part.equals(".."))
                throw new IOException("invalid resource component: " + relative);
        Path output = root.resolve(relative).normalize();
        if (!output.startsWith(root)) throw new IOException("resource path escapes extraction root");
        return output;
    }

    private static InputStream entry(JarFile jar, String name) throws IOException {
        var item = jar.getJarEntry(name);
        if (item == null || item.isDirectory()) throw new IOException("missing JAR entry: " + name);
        return jar.getInputStream(item);
    }

    private static String text(JarFile jar, String name) throws IOException {
        try (InputStream in = entry(jar, name)) {
            return new String(in.readAllBytes(), StandardCharsets.UTF_8);
        }
    }

    private static MessageDigest sha256() {
        try {
            return MessageDigest.getInstance("SHA-256");
        } catch (NoSuchAlgorithmException impossible) {
            throw new AssertionError(impossible);
        }
    }

    private static void extractChecked(JarFile jar, String name, Path output, String sha256) throws IOException {
        if (!sha256.matches("[0-9a-f]{64}")) throw new IOException("invalid SHA-256 for " + name);
        Files.createDirectories(output.getParent());
        MessageDigest digest = sha256();
        try (InputStream in = entry(jar, name); var out = Files.newOutputStream(output)) {
            byte[] buffer = new byte[65536];
            for (int count; (count = in.read(buffer)) != -1; ) {
                digest.update(buffer, 0, count);
                out.write(buffer, 0, count);
            }
        }
        String actual = HexFormat.of().formatHex(digest.digest());
        if (!actual.equals(sha256)) {
            Files.deleteIfExists(output);
            throw new IOException("SHA-256 mismatch for " + name);
        }
    }

    /**
     * The packer preserves the resource audit's canonical compact JSON.
     * A small parser reads the two known maps without adding a JSON library
     * to the size measurement. It supports JSON string escaping.
     */
    private static final class Cursor {
        private final String json;
        private int pos;

        Cursor(String json, String field) throws IOException {
            this.json = json;
            String marker = "\"" + field + "\":";
            pos = json.indexOf(marker);
            if (pos < 0) throw new IOException("missing field: " + field);
            pos += marker.length();
        }

        private char next() throws IOException {
            if (pos >= json.length()) throw new IOException("truncated JSON");
            return json.charAt(pos++);
        }

        private char peek() throws IOException {
            while (pos < json.length() && Character.isWhitespace(json.charAt(pos))) ++pos;
            if (pos >= json.length()) throw new IOException("truncated JSON");
            return json.charAt(pos);
        }

        private void expect(char ch) throws IOException {
            if (peek() != ch) throw new IOException("expected '" + ch + "' at JSON position " + pos);
            ++pos;
        }

        private String string() throws IOException {
            expect('"');
            StringBuilder out = new StringBuilder();
            for (char ch; (ch = next()) != '"'; ) {
                if (ch != '\\') {
                    if (ch < 32) throw new IOException("unescaped control in JSON string");
                    out.append(ch);
                    continue;
                }
                char escaped = next();
                switch (escaped) {
                    case '"', '\\', '/' -> out.append(escaped);
                    case 'b' -> out.append('\b');
                    case 'f' -> out.append('\f');
                    case 'n' -> out.append('\n');
                    case 'r' -> out.append('\r');
                    case 't' -> out.append('\t');
                    case 'u' -> {
                        int cp = 0;
                        for (int i = 0; i < 4; ++i) {
                            int digit = Character.digit(next(), 16);
                            if (digit < 0) throw new IOException("invalid Unicode escape");
                            cp = cp * 16 + digit;
                        }
                        out.append((char) cp);
                    }
                    default -> throw new IOException("invalid JSON escape");
                }
            }
            return out.toString();
        }

        private boolean more(char end) throws IOException {
            if (peek() == end) {
                ++pos;
                return false;
            }
            expect(',');
            return true;
        }

        Map<String, String> stringMap() throws IOException {
            Map<String, String> map = new LinkedHashMap<>();
            expect('{');
            if (peek() == '}') {
                ++pos;
                return map;
            }
            do {
                String key = string();
                expect(':');
                if (map.put(key, string()) != null) throw new IOException("duplicate JSON key: " + key);
            } while (more('}'));
            return map;
        }

        Map<String, List<String>> listMap() throws IOException {
            Map<String, List<String>> map = new LinkedHashMap<>();
            expect('{');
            if (peek() == '}') {
                ++pos;
                return map;
            }
            do {
                String key = string();
                expect(':');
                expect('[');
                List<String> values = new ArrayList<>();
                if (peek() == ']') ++pos;
                else {
                    do {
                        values.add(string());
                    } while (more(']'));
                }
                if (map.put(key, values) != null) throw new IOException("duplicate JSON key: " + key);
            } while (more('}'));
            return map;
        }
    }

    private static Path extractNative(JarFile jar, Path root, String host) throws IOException {
        String index = text(jar, ROOT + "native.index");
        Path nativeRoot = checkedPath(root, "native/" + host);
        int count = 0;
        for (String line : index.split("\n")) {
            if (line.isEmpty()) continue;
            String[] fields = line.split("\t", -1);
            if (fields.length != 3) throw new IOException("invalid native.index");
            if (!fields[0].equals(host)) continue;
            if (fields[1].indexOf('/') != -1) throw new IOException("invalid native filename");
            extractChecked(jar, ROOT + "native/" + host + "/" + fields[1],
                    checkedPath(nativeRoot, fields[1]), fields[2]);
            ++count;
        }
        if (count == 0) throw new IOException("JAR does not contain native libraries for " + host);
        Path library = checkedPath(nativeRoot, libraryName(host));
        if (!Files.isRegularFile(library)) throw new IOException("missing JNI library: " + library);
        return library;
    }

    private static int extractResources(JarFile jar, Path root, String target, String manifest) throws IOException {
        if (!TARGETS.contains(target)) throw new IOException("unknown compilation target: " + target);
        Map<String, String> paths = new Cursor(manifest, "file_map").stringMap();
        int count = 0;
        boolean foundTarget = false;
        for (var item : paths.entrySet()) {
            String name = item.getKey();
            boolean belongs = name.startsWith("targets/" + target + "/pack/");
            if (!belongs && !name.startsWith("clang/include/")) continue;
            extractChecked(jar, RESOURCE_PREFIX + "files/" + item.getValue(),
                    checkedPath(root, name), item.getValue());
            foundTarget |= belongs;
            ++count;
        }
        if (!foundTarget) throw new IOException("JAR does not contain resources for " + target);
        return count;
    }

    /** Extract just the current host's native libraries into a fresh directory. */
    public static Path extractNative(Path output) throws IOException {
        Path root = output.toAbsolutePath().normalize();
        Files.createDirectory(root);
        try (JarFile jar = ownJar()) {
            return extractNative(jar, root, hostId());
        }
    }

    /** Extract a target's sysroot and shared Clang resource headers into a fresh directory. */
    public static Path extractResources(String target, Path output) throws IOException {
        Path root = output.toAbsolutePath().normalize();
        Files.createDirectory(root);
        try (JarFile jar = ownJar()) {
            extractResources(jar, root, target, text(jar, RESOURCE_PREFIX + "manifest.json"));
        }
        return root;
    }

    private static Probe.Result invoke(int op, String... args) {
        byte[][] encoded = Arrays.stream(args).map(s -> s.getBytes(StandardCharsets.UTF_8)).toArray(byte[][]::new);
        return Probe.invoke(op, encoded);
    }

    private static void requireOk(String name, Probe.Result result) throws IOException {
        if (result == null || result.code() != 0 || !result.canRunAgain())
            throw new IOException(name + " failed: " + (result == null ? "null" : result.code() + " "
                    + new String(result.diagnostics(), StandardCharsets.UTF_8)));
    }

    /** Linux x64 packaging smoke: use the actual extracted headers and in-process Clang + LLD. */
    private static void smoke(Path root) throws IOException {
        String host = hostId();
        final String target = "linux-x64";
        try (JarFile jar = ownJar()) {
            String manifest = text(jar, RESOURCE_PREFIX + "manifest.json");
            Path library = extractNative(jar, root, host);
            int count = extractResources(jar, root, target, manifest);
            System.load(library.toString());
            Probe.Result before = invoke(4);
            requireOk("JVM signal snapshot", before);
            if (before.diagnostics().length == 0) throw new IOException("empty signal snapshot");

            Path src = root.resolve("packaging-smoke.c");
            Path obj = root.resolve("packaging-smoke.o");
            Path so = root.resolve("packaging-smoke.so");
            Files.writeString(src, "#include <stdint.h>\n#include <stddef.h>\n#include <stdio.h>\n"
                    + "int gdcc_packaging_smoke(void) { return (int)sizeof(uint32_t); }\n",
                    StandardCharsets.UTF_8);
            Path resourceDir = root.resolve("clang");
            List<String> cc = new ArrayList<>(List.of("clang", "--no-default-config",
                    "-target", "x86_64-linux-gnu", "-resource-dir", resourceDir.toString(),
                    "-nostdinc", "-isystem", resourceDir.resolve("include").toString()));
            var includeDirs = new Cursor(manifest, "target_include_directories").listMap().get(target);
            if (includeDirs == null || includeDirs.isEmpty()) throw new IOException("missing target include order");
            for (String dir : includeDirs) {
                Path include = checkedPath(root, "targets/" + target + "/" + dir);
                if (!Files.isDirectory(include)) throw new IOException("missing sysroot include: " + include);
                cc.add("-isystem");
                cc.add(include.toString());
            }
            cc.addAll(List.of("-D__GLIBC_MINOR__=17", "-D_DEFAULT_SOURCE=1", "-std=c23",
                    "-O2", "-fPIC", "-fno-lto", "-fno-sanitize=all", "-fno-stack-protector",
                    "-c", src.toString(), "-o", obj.toString()));
            requireOk("embedded Clang compilation", invoke(0, cc.toArray(String[]::new)));
            if (!Files.isRegularFile(obj) || Files.size(obj) == 0) throw new IOException("missing compiler output");
            requireOk("embedded LLD link", invoke(1, "ld.lld", "-shared", "-o", so.toString(), obj.toString()));
            if (!Files.isRegularFile(so) || Files.size(so) == 0) throw new IOException("missing linker output");
            Probe.Result after = invoke(4);
            requireOk("post-compile JVM signal snapshot", after);
            if (!Arrays.equals(before.diagnostics(), after.diagnostics()))
                throw new IOException("JVM signal snapshot changed during packaged compiler invocation");
            System.out.printf("JAR_SMOKE_OK host=%s target=%s verified_resource_files=%d object_bytes=%d shared_bytes=%d%n",
                    host, target, count, Files.size(obj), Files.size(so));
        }
    }

    public static void main(String[] args) throws IOException {
        if (args.length == 0) {
            System.out.println("GDCC compiler distribution-size probe, not the production GDCC API.");
            System.out.println("Usage: java --enable-native-access=ALL-UNNAMED -jar FILE.jar smoke");
            System.out.println("       java -jar FILE.jar extract TARGET FRESH_OUTPUT_DIRECTORY");
            return;
        }
        if (args.length == 1 && args[0].equals("smoke")) {
            Path root = Files.createTempDirectory("gdcc-jar-smoke-").toAbsolutePath().normalize();
            try {
                smoke(root);
            } finally {
                try (var paths = Files.walk(root)) {
                    for (Path path : paths.sorted(Comparator.reverseOrder()).toList()) {
                        try {
                            Files.deleteIfExists(path);
                        } catch (IOException loadedLibraryOnWindows) {
                            path.toFile().deleteOnExit();
                        }
                    }
                }
            }
            return;
        }
        if (args.length == 3 && args[0].equals("extract")) {
            Path root = Path.of(args[2]).toAbsolutePath().normalize();
            Files.createDirectory(root);
            try (JarFile jar = ownJar()) {
                Path library = extractNative(jar, root, hostId());
                int count = extractResources(jar, root, args[1], text(jar, RESOURCE_PREFIX + "manifest.json"));
                System.out.printf("JAR_EXTRACT_OK host=%s native=%s target=%s verified_resource_files=%d%n",
                        hostId(), library, args[1], count);
            }
            return;
        }
        throw new IllegalArgumentException("expected smoke or extract TARGET FRESH_OUTPUT_DIRECTORY");
    }
}
