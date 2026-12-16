<?php
// Copyright 2026 Canonical Ltd.
// See LICENSE file for licensing details.

// Checks that the SimpleSAMLphp installed in the rock refuses XML signature transforms that SAML
// does not allow (CVE-2026-49289), and that it still accepts the transforms that SAML does allow.

declare(strict_types=1);

use RobRichards\XMLSecLibs\XMLSecurityDSig;
use SAML2\Utils;

const ENVELOPED = 'http://www.w3.org/2000/09/xmldsig#enveloped-signature';
const XPATH_FILTER = 'http://www.w3.org/TR/1999/REC-xpath-19991116';
const PROHIBITED = 'SHOULD NOT contain transforms other than';
const TOO_MANY = 'more than two transform-operations';

require ($argv[1] ?? '/usr/share/simplesamlphp') . '/lib/_autoload.php';

/**
 * Build a SAML response whose digest is valid for the transforms SAML allows, then declare $transforms.
 *
 * No key is needed: the validator processes the transforms and checks the digest before it
 * looks at the signature value.
 */
function buildResponse(array $transforms): DOMDocument
{
    $doc = new DOMDocument();
    $doc->loadXML(
        '<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" ID="_response" Version="2.0">'
        . '<samlp:Status/></samlp:Response>'
    );
    $root = $doc->documentElement;

    $signature = new XMLSecurityDSig();
    $signature->setCanonicalMethod(XMLSecurityDSig::EXC_C14N);
    $signature->addReferenceList(
        [$root],
        XMLSecurityDSig::SHA256,
        [ENVELOPED, XMLSecurityDSig::EXC_C14N],
        ['id_name' => 'ID', 'overwrite' => false]
    );
    $signature->insertSignature($root, $root->firstChild);

    $declared = $doc->getElementsByTagNameNS(XMLSecurityDSig::XMLDSIGNS, 'Transforms')->item(0);
    $declared->replaceChildren();
    foreach ($transforms as $algorithm) {
        $transform = $doc->createElementNS(XMLSecurityDSig::XMLDSIGNS, 'ds:Transform');
        $transform->setAttribute('Algorithm', $algorithm);
        if ($algorithm === XPATH_FILTER) {
            $transform->appendChild($doc->createElementNS(XMLSecurityDSig::XMLDSIGNS, 'ds:XPath', '1 = 1'));
        }
        $declared->appendChild($transform);
    }

    // Parse it again, as the validator receives it from a request.
    $parsed = new DOMDocument();
    $parsed->loadXML($doc->saveXML());
    return $parsed;
}

$cases = [
    'allowed transforms' => [[ENVELOPED, XMLSecurityDSig::EXC_C14N], null],
    'XPath filter transform' => [[ENVELOPED, XPATH_FILTER], PROHIBITED],
    'three transforms' => [[ENVELOPED, XMLSecurityDSig::EXC_C14N, XMLSecurityDSig::EXC_C14N], TOO_MANY],
];

$failed = false;
foreach ($cases as $case => [$transforms, $expected]) {
    $doc = buildResponse($transforms);
    try {
        Utils::validateElement($doc->documentElement);
        $actual = null;
    } catch (Exception $e) {
        $actual = $e->getMessage();
    }
    $ok = $expected === null ? $actual === null : ($actual !== null && str_contains($actual, $expected));
    $failed = $failed || !$ok;
    printf("%s: %s: %s\n", $ok ? 'ok' : 'FAIL', $case, $actual ?? 'accepted');
}

exit($failed ? 1 : 0);
