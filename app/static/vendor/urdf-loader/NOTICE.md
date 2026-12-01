# urdf-loader (vendored)

- 원본: https://github.com/gkjohnson/urdf-loaders (npm `urdf-loader@0.13.1`)
- 라이선스: Apache-2.0
- 포함 파일: `src/URDFLoader.js`, `src/URDFClasses.js` (수정 없음)
- 의존: three (>=0.152). `three/examples/jsm/loaders/{STLLoader,ColladaLoader}.js` 를 import 한다.
  `viewer.html` 의 importmap 에 `three/examples/jsm/` 가 매핑되어 있어야 한다.
- 업데이트: `npm pack urdf-loader@<버전>` 후 `src/` 의 두 파일을 교체한다.
