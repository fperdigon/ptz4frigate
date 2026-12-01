#!/usr/bin/env python3
"""Exactly five read-only SOAP requests; exit immediately on ANY error, no retries."""
import os
import sys
import urllib.request
import xml.etree.ElementTree as ET
import proxy as p


def main():
    """Verify the local proxy with exactly five read-only SOAP requests on success.

    Stop immediately on any error without retrying. Check capabilities, profiles,
    configuration options, presets, and status for profile_1, including public
    address rewriting, FOV support, and the Position.PanTilt required by Frigate.

    Returns:
        None.

    Raises:
        KeyError: if PROXY_USER, PROXY_PASSWORD, or PUBLIC_URL is missing.
        RuntimeError: if the PTZ configuration is missing or a SOAP fault arrives.
        AssertionError: if a required address, translation space, or position fails validation.
        urllib.error.URLError: if a request fails, including HTTP errors.
        OSError: if a network operation fails or times out.
        ValueError: if a response contains unsafe XML.
        ET.ParseError: if a response is not well-formed XML.

    Side effects:
        Read environment settings, send authenticated requests to localhost port
        8899 with a 15-second timeout, and print status and verification results.
    """
    device = 'http://www.onvif.org/ver10/device/wsdl'
    media = 'http://www.onvif.org/ver10/media/wsdl'
    calls = [('GetCapabilities', device), ('GetProfiles', media), ('GetConfigurationOptions', p.PTZ), ('GetPresets', p.PTZ), ('GetStatus', p.PTZ)]
    config_token = None
    for op, ns in calls:
        body = ET.Element(p.q(ns, op))
        if op == 'GetCapabilities':
            ET.SubElement(body, p.q(ns, 'Category')).text = 'All'
        if op == 'GetConfigurationOptions':
            if config_token is None:
                raise RuntimeError('No profile_1 PTZ configuration; stopped')
            ET.SubElement(body, p.q(ns, 'ConfigurationToken')).text = config_token
        if op in ('GetPresets', 'GetStatus'):
            ET.SubElement(body, p.q(ns, 'ProfileToken')).text = 'profile_1'
        root = p.soap(body)
        p.sign(root, os.environ['PROXY_USER'], os.environ['PROXY_PASSWORD'])
        req = urllib.request.Request('http://127.0.0.1:8899/onvif/service', data=p.serialize(root), headers={'Content-Type': 'application/soap+xml'})
        with urllib.request.urlopen(req, timeout=15) as response:
            root = p.parse(response.read(2_000_001))
        if any(p.local(e.tag) == 'Fault' for e in root.iter()):
            raise RuntimeError('SOAP fault; stopped without retry')
        if op == 'GetCapabilities':
            urls = [e.text for e in root.iter() if p.local(e.tag) == 'XAddr' and e.text]
            urls += [v for e in root.iter() for k, v in e.attrib.items() if p.local(k) == 'XAddr']
            assert urls and all(u == os.environ['PUBLIC_URL'] for u in urls), 'XAddr rewrite failed'
        if op == 'GetProfiles':
            for profile in root.iter(p.q(media, 'Profiles')):
                if profile.get('token') == 'profile_1':
                    config = profile.find(p.q(p.TT, 'PTZConfiguration'))
                    if config is not None:
                        config_token = config.get('token')
                        assert config.find(p.q(p.TT, 'DefaultRelativePanTiltTranslationSpace')) is not None
        if op == 'GetConfigurationOptions':
            assert any(e.text == p.FOV for e in root.iter(p.q(p.TT, 'URI'))), 'Missing FOV space'
        if op == 'GetStatus':
            assert root.find('.//' + p.q(p.TT, 'Position') + '/' + p.q(p.TT, 'PanTilt')) is not None, 'Frigate requires Position.PanTilt'
            move = root.find('.//' + p.q(p.TT, 'MoveStatus') + '/' + p.q(p.TT, 'PanTilt'))
            print('GetStatus MoveStatus:', move.text if move is not None else 'absent; consider emulation')
        print(op + ': OK')

if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # Do not expose upstream fault bodies or credentials.
        print('Verification STOPPED: ' + type(exc).__name__ + '; no retries', file=sys.stderr)
        sys.exit(1)
