import CoreML
import CoreMLLLM
import Darwin
import Foundation
import Tokenizers

@main
struct HOSMLKVSmoke {
    struct Failure: Error {
        let detail: String
    }

    static func main() async {
        do {
            try await run()
        } catch {
            FileHandle.standardError.write(Data("MLKV smoke failed: \(error)\n".utf8))
            exit(1)
        }
    }

    static func say(_ text: String) {
        FileHandle.standardOutput.write(Data("\(text)\n".utf8))
    }

    static func run() async throws {
        let warm = CommandLine.arguments.count == 4 && CommandLine.arguments[3] == "--warm-markers"
        guard CommandLine.arguments.count == 3 || warm else {
            throw Failure(detail: "Expected verified model and tokenizer directories")
        }
        let modelRoot = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let tokenizerRoot = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
        let packageRoot = modelRoot.appendingPathComponent("qwen3_5_0_8b_decode_chunks_mlkv",
                                                          isDirectory: true)
        let files = FileManager.default
        let embedding = packageRoot.appendingPathComponent("embed_weight.bin")
        let attributes = try files.attributesOfItem(atPath: embedding.path)
        guard (attributes[.size] as? NSNumber)?.int64Value == 508559360 else {
            throw Failure(detail: "Unexpected pinned embedding length")
        }
        let clock = ContinuousClock()
        for chunk in ["chunk_a", "chunk_b", "chunk_c", "chunk_d"] {
            let source = packageRoot.appendingPathComponent("\(chunk).mlpackage")
            let destination = packageRoot.appendingPathComponent("\(chunk).mlmodelc")
            guard files.fileExists(atPath: source.path), !files.fileExists(atPath: destination.path) else {
                throw Failure(detail: "Expected a fresh pinned package for \(chunk)")
            }
            let start = clock.now
            let compiled = try await MLModel.compileModel(at: source)
            try files.moveItem(at: compiled, to: destination)
            say("HOS_MLKV_COMPILED \(chunk) \(clock.now - start)")
        }

        let tokenizer = try await AutoTokenizer.from(modelFolder: tokenizerRoot)
        let prompt = """
        Record: The active release queue code is LIME. An archived queue code is PLUM.
        Question: What is the active release queue code?
        Reply with the code only.
        Answer:
        """
        let promptIDs = try boundedInput(tokenizer, prompt)
        var secondIDs: [Int32] = []
        if warm {
            secondIDs = try boundedInput(tokenizer, prompt
                .replacingOccurrences(of: "is LIME.", with: "is MINT.")
                .replacingOccurrences(of: "is PLUM.", with: "is LIME."))
        }
        let generator = Qwen35MLKVGenerator(cfg: .default0_8B)
        generator.setModelFolder(modelRoot)
        try await generator.load()
        if warm {
            try await runWarm(generator, tokenizer, first: promptIDs, second: secondIDs)
        } else {
            try await generate(generator, tokenizer, promptIDs, prefix: "HOS_MLKV_RESULT")
        }
    }

    static func boundedInput(_ tokenizer: any Tokenizer, _ prompt: String) throws -> [Int32] {
        let promptIDs = tokenizer.encode(text: prompt).map(Int32.init)
        let outputCap = 16
        guard !promptIDs.isEmpty, promptIDs.count <= 128, promptIDs.count + outputCap <= 2048 else {
            throw Failure(detail: "Prompt exceeded the bounded input or model context")
        }
        return promptIDs
    }

    static func generate(_ generator: Qwen35MLKVGenerator, _ tokenizer: any Tokenizer, _ promptIDs: [Int32],
                         prefix: String, witness: [String: Any] = [:]) async throws {
        say("HOS_MLKV_BEGIN_GENERATION \(promptIDs.count) \(generator.status)")
        let tokens = try await generator.generate(inputIds: promptIDs, maxNewTokens: 16,
                                                  temperature: 0) { token in
            say("HOS_MLKV_TOKEN \(token)")
        }
        var result: [String: Any] = [
            "prompt_tokens": promptIDs.count,
            "token_ids": tokens,
            "answer": tokenizer.decode(tokens: tokens.map(Int.init), skipSpecialTokens: true),
            "prefill_ms": generator.prefillMs,
            "decode_ms_avg": generator.decodeMsAvg,
        ]
        result.merge(witness) { _, value in value }
        try report(prefix, result)
    }

    static func report(_ prefix: String, _ result: [String: Any]) throws {
        let json = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
        say("\(prefix) \(String(decoding: json, as: UTF8.self))")
    }

    static func request(timeout: Int32) throws -> String? {
        var input = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)
        let ready = Darwin.poll(&input, 1, timeout)
        if ready == 0 { return nil }
        guard ready == 1, input.revents & Int16(POLLIN) != 0, let line = readLine() else {
            throw Failure(detail: "The private warm request pipe closed or failed")
        }
        return line
    }

    static func runWarm(_ generator: Qwen35MLKVGenerator, _ tokenizer: any Tokenizer,
                        first: [Int32], second: [Int32]) async throws {
        let instance = UUID().uuidString.lowercased()
        let identity: [String: Any] = ["instance": instance, "pid": ProcessInfo.processInfo.processIdentifier]
        try report("HOS_MLKV_WARM_READY", identity)
        for (marker, prompt) in [("first", first), ("second", second)] {
            guard try request(timeout: 10_000) == marker else {
                throw Failure(detail: "The next private marker was absent or unexpected")
            }
            try await generate(generator, tokenizer, prompt, prefix: "HOS_MLKV_WARM_RESULT",
                               witness: identity.merging(["request": marker]) { _, value in value })
        }
        let clock = ContinuousClock()
        let started = clock.now
        guard try request(timeout: 3_000) == nil else {
            throw Failure(detail: "The bounded warm fixture received an extra marker")
        }
        let elapsed = (clock.now - started).components
        let millis = Double(elapsed.seconds) * 1_000 + Double(elapsed.attoseconds) / 1e15
        try report("HOS_MLKV_WARM_IDLE", identity.merging(["idle_ms": millis]) { _, value in value })
    }
}
