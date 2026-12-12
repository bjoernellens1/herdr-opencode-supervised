import CoreML
import CoreMLLLM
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
        guard CommandLine.arguments.count == 3 else {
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
        let promptIDs = tokenizer.encode(text: prompt).map(Int32.init)
        let outputCap = 16
        guard !promptIDs.isEmpty, promptIDs.count <= 128, promptIDs.count + outputCap <= 2048 else {
            throw Failure(detail: "Prompt exceeded the bounded input or model context")
        }

        let generator = Qwen35MLKVGenerator(cfg: .default0_8B)
        generator.setModelFolder(modelRoot)
        try await generator.load()
        say("HOS_MLKV_BEGIN_GENERATION \(promptIDs.count) \(generator.status)")
        let tokens = try await generator.generate(inputIds: promptIDs, maxNewTokens: outputCap,
                                                  temperature: 0) { token in
            say("HOS_MLKV_TOKEN \(token)")
        }
        let result: [String: Any] = [
            "prompt_tokens": promptIDs.count,
            "token_ids": tokens,
            "answer": tokenizer.decode(tokens: tokens.map(Int.init), skipSpecialTokens: true),
            "prefill_ms": generator.prefillMs,
            "decode_ms_avg": generator.decodeMsAvg,
        ]
        let json = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
        say("HOS_MLKV_RESULT \(String(decoding: json, as: UTF8.self))")
    }
}
