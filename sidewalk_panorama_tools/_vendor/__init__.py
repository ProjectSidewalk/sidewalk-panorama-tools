"""Third-party code carried verbatim, so a consumer needs no submodule and no ``sys.path`` edit.

``depth_anything_v2/`` is upstream Depth Anything V2's ``metric_depth/depth_anything_v2`` subtree at commit
``a561b849ebae10a6f5ef49e26c83cbbcd36c71bf`` (https://github.com/DepthAnything/Depth-Anything-V2), every file
byte for byte, with upstream's notice file beside them. Nothing in it is edited and nothing is added; its imports
are relative, so it imports as ``sidewalk_panorama_tools._vendor.depth_anything_v2`` as it is.
``tests/fixtures/mono_depth/vendor_manifest.json`` holds the hash of every file and ``tests/test_mono_depth.py``
checks them. Use it through :mod:`sidewalk_panorama_tools.mono_depth`, never directly; it needs torch, torchvision
and OpenCV.
"""
