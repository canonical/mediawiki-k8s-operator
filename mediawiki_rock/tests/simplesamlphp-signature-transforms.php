<?php
// Copyright 2026 Canonical Ltd.
// See LICENSE file for licensing details.

// Checks that the SimpleSAMLphp installed in the rock refuses XML signature transforms that SAML
// does not allow (CVE-2026-49289), on both of the signature validators it ships, and that it
// still accepts the transforms that SAML does allow.

declare(strict_types=1);

use RobRichards\XMLSecLibs\XMLSecurityDSig;
use SAML2\Utils;
use SimpleSAML\XML\Validator;

const ENVELOPED = 'http://www.w3.org/2000/09/xmldsig#enveloped-signature';
const XPATH_FILTER = 'http://www.w3.org/TR/1999/REC-xpath-19991116';
const PROHIBITED = 'SHOULD NOT contain transforms other than';
const TOO_MANY = 'more than two transform-operations';

require ($argv[1] ?? '/usr/share/simplesamlphp') . '/lib/_autoload.php';

/**
 * Build a document whose digest is valid for the transforms SAML allows, then declare $transforms.
 *
 * No key is needed: both validators process the transforms and check the digest before they
 * look at the signature value.
 */
function buildDocument(string $xml, string $idName, array $transforms): DOMDocument
{
    $doc = new DOMDocument();
    $doc->loadXML($xml);
    $root = $doc->documentElement;

    $signature = new XMLSecurityDSig();
    $signature->setCanonicalMethod(XMLSecurityDSig::EXC_C14N);
    $signature->addReferenceList(
        [$root],
        XMLSecurityDSig::SHA256,
        [ENVELOPED, XMLSecurityDSig::EXC_C14N],
        ['id_name' => $idName, 'overwrite' => false]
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

    // Parse it again, as the validators receive it from a request.
    $parsed = new DOMDocument();
    $parsed->loadXML($doc->saveXML());
    return $parsed;
}

/** Return the message of the exception thrown by $validate, or null if it threw none. */
function failure(callable $validate): ?string
{
    try {
        $validate();
    } catch (Exception $e) {
        return $e->getMessage();
    }
    return null;
}

$validators = [
    'SAML2\Utils::validateElement' => [
        '<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" ID="_response" Version="2.0">'
        . '<samlp:Status/></samlp:Response>',
        'ID',
        static fn (DOMDocument $doc) => Utils::validateElement($doc->documentElement),
        // The digest is valid, so the element is accepted.
        null,
    ],
    'SimpleSAML\XML\Validator' => [
        '<Response xmlns="urn:oasis:names:tc:SAML:1.0:protocol" ResponseID="_response" MajorVersion="1"'
        . ' MinorVersion="1"><Status/></Response>',
        'ResponseID',
        static fn (DOMDocument $doc) => new Validator($doc, ['ResponseID', 'AssertionID']),
        // The digest is valid, so validation proceeds to the signature value, which is absent.
        'Error loading key to handle XML signature',
    ],
];

$failed = false;
foreach ($validators as $name => [$xml, $idName, $validate, $allowedOutcome]) {
    $cases = [
        'allowed transforms' => [[ENVELOPED, XMLSecurityDSig::EXC_C14N], $allowedOutcome],
        'XPath filter transform' => [[ENVELOPED, XPATH_FILTER], PROHIBITED],
        'three transforms' => [[ENVELOPED, XMLSecurityDSig::EXC_C14N, XMLSecurityDSig::EXC_C14N], TOO_MANY],
    ];
    foreach ($cases as $case => [$transforms, $expected]) {
        $doc = buildDocument($xml, $idName, $transforms);
        $actual = failure(static fn () => $validate($doc));
        $ok = $expected === null ? $actual === null : ($actual !== null && str_contains($actual, $expected));
        $failed = $failed || !$ok;
        printf("%s: %s, %s: %s\n", $ok ? 'ok' : 'FAIL', $name, $case, $actual ?? 'accepted');
    }
}

exit($failed ? 1 : 0);
