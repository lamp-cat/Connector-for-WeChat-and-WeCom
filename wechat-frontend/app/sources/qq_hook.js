'use strict';
function emit(payload) {
  send(['frida:stdout', JSON.stringify(payload) + '\n']);
}
const seen = new Set();
const hooked = new Set();
let installed = 0;
let pbkdfCalls = 0;

function hex(ptr, len) {
  return Array.from(new Uint8Array(ptr.readByteArray(len)), b => b.toString(16).padStart(2, '0')).join('');
}

function recordCandidate(value, extra) {
  if (!value || seen.has(value)) return;
  seen.add(value);
  emit(Object.assign({type: 'candidate', value: value}, extra || {}));
}

function hookAddr(addr, callbacks) {
  if (!addr || hooked.has(addr.toString())) return;
  hooked.add(addr.toString());
  Interceptor.attach(addr, callbacks);
  installed++;
}

function hookPBKDF2(addr) {
  hookAddr(addr, {
    onEnter(args) {
      this.record = null;
      try {
        pbkdfCalls++;
        const passLen = args[1].toInt32();
        const saltLen = args[3].toInt32();
        const iter = args[4].toInt32();
        const keyLen = args[6].toInt32();
        if (saltLen < 8 || saltLen > 32 || keyLen !== 32 || iter < 2) return;
        if (passLen > 0 && passLen <= 128) {
          try {
            this.pass = args[0].readUtf8String(passLen);
          } catch (_) {
            this.pass = null;
          }
        }
        this.passHex = (passLen > 0 && passLen <= 64) ? hex(args[0], passLen) : null;
        this.salt = hex(args[2], saltLen);
        this.iter = iter;
        this.out = args[7];
        this.record = true;
      } catch (_) {
        this.record = null;
      }
    },
    onLeave(retval) {
      if (!this.record || retval.toInt32() !== 1) return;
      try {
        if (this.pass && this.iter >= 100) {
          recordCandidate(this.pass, {iter: this.iter, salt: this.salt, kind: 'passphrase'});
        }
        if (this.passHex && this.iter >= 100) {
          recordCandidate('hex:' + this.passHex, {iter: this.iter, salt: this.salt, kind: 'raw_hex'});
        }
        if (this.iter >= 100) {
          recordCandidate('hex:' + hex(this.out, 32), {iter: this.iter, salt: this.salt, kind: 'derived_hex'});
        }
      } catch (_) {}
    }
  });
}

function hookCommonCrypto(addr) {
  hookAddr(addr, {
    onEnter(args) {
      this.record = null;
      try {
        if (args[0].toUInt32() !== 2 || args[4].toUInt32() !== 16 || args[8].toUInt32() !== 32) return;
        const iter = args[6].toUInt32();
        if (iter < 100) return;
        const passLen = args[2].toUInt32();
        if (passLen > 0 && passLen <= 128) {
          try { this.pass = args[1].readUtf8String(passLen); } catch (_) { this.pass = null; }
        }
        this.out = args[7];
        this.iter = iter;
        this.record = true;
      } catch (_) { this.record = null; }
    },
    onLeave(retval) {
      if (!this.record || retval.toInt32() !== 0) return;
      try {
        if (this.pass) recordCandidate(this.pass, {iter: this.iter, kind: 'cc_passphrase'});
        recordCandidate('hex:' + hex(this.out, 32), {iter: this.iter, kind: 'cc_derived'});
      } catch (_) {}
    }
  });
}

function scanModules() {
  for (const m of Process.enumerateModules()) {
    if (m.name === 'libcrypto.dylib' || m.path.includes('QQ.app')) {
      try {
        const exports = m.enumerateExports();
        for (const exp of exports) {
          if (exp.name === 'PKCS5_PBKDF2_HMAC' || exp.name === 'PKCS5_PBKDF2_HMAC_SHA1') {
            hookPBKDF2(exp.address);
          }
        }
      } catch (_) {}
    }
  }
  hookCommonCrypto(Module.findGlobalExportByName('CCKeyDerivationPBKDF'));
}

const dlopenAddr = Module.findGlobalExportByName('dlopen');
if (dlopenAddr) {
  Interceptor.attach(dlopenAddr, {
    onEnter(args) {
      try {
        this.path = args[0].isNull() ? '' : args[0].readUtf8String();
      } catch (_) { this.path = ''; }
    },
    onLeave(retval) {
      if (!retval.isNull() && this.path && (this.path.includes('libcrypto') || this.path.includes('wrapper'))) {
        scanModules();
      }
    }
  });
}

scanModules();
let ticks = 0;
setInterval(() => {
  ticks++;
  scanModules();
  if (ticks % 4 === 0) {
    emit({type: 'activity', hooks: installed, candidates: seen.size, pbkdf_calls: pbkdfCalls});
  }
}, 250);
emit({type: 'installed', count: installed, pid: Process.id});
