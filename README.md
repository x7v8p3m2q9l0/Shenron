# 🐉 Shenron Python Obfuscator

<div align="center">

![Shenron Banner](https://raw.githubusercontent.com/nguyenxuantrinhnotpd/Shenron/refs/heads/main/example.png)

**A powerful Dragon Ball-themed Python code obfuscator**

[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://python.org)
[![License](https://img.shields.io/badge/License-Eclipse%20Public-green.svg)](LICENSE)
[![Telegram](https://img.shields.io/badge/Telegram-@CalceIsMe-blue.svg)](https://t.me/CalceIsMe)

*Transform your Python code with the power of the Eternal Dragon!*

</div>

## 🌟 Features

- **🔐 Advanced Code Obfuscation**: Multi-layer protection using custom encoding with Dragon Ball emojis
- **🛡️ Anti-Debugging Protection**: Built-in checks against code modification and hook detection
- **🗜️ Multi-Compression**: Uses Base64, BZ2, ZLIB, and LZMA compression layers
- **🎭 Built-in Hiding**: Option to hide Python built-in functions
- **🗑️ Junk Code Injection**: Adds meaningless code to confuse reverse engineers
- **✨ F-String Conversion**: Automatically converts f-strings to join operations
- **🎨 Beautiful CLI**: Colorful command-line interface with Dragon Ball theme
- **💻 VM**: A custom ISA bytecode VM with standalone generated artifacts

## 🚀 Installation

### Prerequisites
- CPython 3.11, 3.13, 3.14, or 3.15 for the validated CLI and VM round trips.
- The standard-library `bz2`, `zlib`, and `lzma` modules for compression.
- The repository's offline `vendor/` dependency bundle; no network installation is required.

A compressed CLI artifact is tied to the minor Python version that generated
it; use the same version to run that artifact.

### Quick Install
```bash
git clone https://github.com/nguyenxuantrinhnotpd/Shenron.git
cd Shenron
python shenron.py
```

To install the pinned dependencies into a separate target instead of using the
extracted bundle, run the offline command in [`vendor/README.md`](vendor/README.md).

## 📖 Usage

1. **Run the obfuscator**:
   ```bash
   python shenron.py
   ```
TIP: Make sure the script is in your folder or drag the file and drop it in your terminal
2. **Enter your file name** when prompted :
   ```
   >> Enter Your File Name: your_script.py
   ```

3. **Choose obfuscation options**:
   - Hide builtins (Y/n): Recommended for better protection
   - Use VM (Y/n): Execute the program through the custom VM
   - Add junk code (Y/n): Recommended for advanced obfuscation

4. **Get your obfuscated file**:
   ```
   >> Saved in obf-your_script.py
   >> Done in 2.345s
   ```

## Compatibility and validation

- The VM test matrix covers CPython 3.11, 3.13, 3.14, and 3.15.
- Tests cover PEP 695 type parameters and aliases (including lazy values and
  PEP 696 defaults) on 3.13+, and template strings on 3.14+.
- Standalone VM artifacts can be run with Python's `-I` option and do not import
  the Shenron package at run time.
- The CLI's compression stages require the standard-library compression modules
  listed above; the validated compressed CLI round trip passes on all four versions.

## 🎯 How It Works

### 1. **Dragon Ball Encoding**
Shenron uses a custom character mapping system that replaces standard Base64 characters with Dragon Ball-themed emojis:

```python3
string = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
custom = '🐉🐲⭐✦✧✨💫🌠⚡🔥💥☄️🌪❄️🌀🥋🥊⚔️👊🙌👐🟠🔴🟡🟢🔵🟣⚫⚪👽🤖👺🐢🐒🦍👑💎🔮🍑🍗🍚🍶🏯⛩⛰🛡👑🧙‍♂️🤜🤛😡😤🥵🤯🌌🌍🌑☀️🌠'
```

### 2. **Multi-Layer Compression**
Your code goes through multiple compression stages:
- **LZMA** compression
- **ZLIB** compression  
- **BZ2** compression
- **Base64 A85** encoding
- **Custom emoji encoding**

### 3. **Anti-Tampering Protection**
Built-in checks prevent:
- File modification detection
- Hook detection on critical functions
- Runtime manipulation attempts
### 4. **VM Protection**
It executes the program through the custom bytecode VM; the generated VM source
is standalone and does not require the Shenron package.

## 🛠️ Advanced Features

### Class Structure
- **`CapsuleCorp`**: Main initialization and environment setup
- **`DragonRadar`**: Handles decompression of obfuscated data
- **`ShenronSummoner`**: Executes the final decoded bytecode

### Protection Mechanisms
```python
# File integrity check
if len(open(__file__, 'rb').read().splitlines()) != 59:
    print(">> Don't Edit This File")
    sys.exit()

# Hook detection
if str(print) != '<built-in function print>':
    print('Hook hả con trai')
    sys.exit()
```

## 📊 Obfuscation Process

```mermaid
graph TD
    A[Original Python Code] --> B[Creates VM]
    B --> C[F-String Conversion]
    C --> D[Built-in Hiding]
    D --> E[String/Int Obfuscation]
    E --> F[Junk Code Injection]
    F --> G[AST Compilation]
    G --> H[Marshal Serialization]
    H --> I[Multi-Layer Compression]
    I --> J[Custom Emoji Encoding]
    J --> K[Protected Output File]
```

## 🎮 Dragon Ball Theme

Shenron embraces the Dragon Ball universe with:
- **Character names** as variable names (Goku, Vegeta, Frieza, etc.)
- **Dragon Ball emojis** for encoding
- **Capsule Corp** and **Dragon Radar** class names
- **Kamehameha** and **Shenron** function references

## ⚠️ Disclaimer

This tool is for educational and legitimate protection purposes only. The author is not responsible for any misuse of this software. Always ensure you have the right to obfuscate the code you're working with.

## 🤝 Contributing

Contributions are welcome! Please feel free to submit a Pull Request. For major changes, please open an issue first to discuss what you would like to change.

## 📞 Contact

- **Author**: Nguyễn Xuân Trịnh
- **Telegram**: [@CalceIsMe](https://t.me/CalceIsMe)
- **GitHub**: [@nguyenxuantrinhdznotpd](https://github.com/nguyenxuantrinhdznotpd)
- **Tutorial Video**: [Watch on YouTube](https://www.youtube.com/watch?v=8yXEvIRFCwc&list=PLS0WF70AJy04pZ-OQwlsjuXiJL_3B9Oc4&index=4)

## Contributors
- [x7v8p3m2q9l0](https://github.com/x7v8p3m2q9l0)
## 📄 License

This project is licensed under the Eclipse Public License 2.0 - see the [LICENSE](LICENSE) file for details.

---

<div align="center">

**🐉 "Your wish has been granted!" - Shenron**

*Made with ❤️ and Python*

</div>
